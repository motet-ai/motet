"""
Motet - CLI output contract

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The one contract every ``motet`` command keeps for scripts and coding
    agents: a failure exits non-zero, and with ``--json`` the command prints
    one JSON document on stdout, its result or, on failure,
    ``{"ok": false, "error": {"kind", "message", "status", "hint", "details"}}``
    (``status``, ``hint`` and ``details`` only when known).

    ``MotetGroup`` is the root group's class. It notices ``--json`` on the
    command line before the command runs, turns any exception a command
    raises into a ``CliError`` (``cli_failure``), and prints any failure (a
    ``ClickException``, a usage error, a connection error) as the JSON error
    document with the right exit code.
    ``CliError`` is the exception commands raise for a failure a machine can
    branch on (``kind``: ``api``, ``connection``, ``input``, ``error``).
    ``name_value_pairs`` reads repeated ``NAME=VALUE`` options, refusing a
    malformed one as an ``input`` failure.

Dependencies:
    - click: exceptions, options and the group class
    - requests: connection errors the API helpers do not wrap

Usage:
    from ._output import CliError, emit_json, json_option

    @group.command("list")
    @json_option()
    @api_url_option()
    def list_things(as_json: bool, api_url: str) -> None:
        data = api_request("GET", f"{api_url}/api/v1/things", headers=get_api_headers()).json()
        if as_json:
            emit_json(data)
            return
        ...

    raise CliError("invalid JSON for --params: Expecting value", kind="input")
    name_value_pairs(("REGION=eu",), "--env")   # {"REGION": "eu"}; "REGION" alone is an input failure

    @group.command("get")
    @json_flag()  # output is JSON already; the flag keeps the failure contract
    @api_url_option()
    def get_thing(api_url: str) -> None: ...

Notes:
    - Exit codes: 0 success, 1 a failure (``ClickException``, ``CliError``,
      a connection error, an unexpected exception), 2 a usage error.
    - Any other exception a command raises becomes a ``CliError`` here
      (``cli_failure``: a connection or API error, ``input`` for bad JSON, a
      missing file or a bad value, else ``error``), so commands need no
      catch-all of their own. ``MOTET_CLI_TRACEBACK=1`` shows the traceback
      instead (text mode).
    - ``--json`` is detected anywhere before ``--`` on the command line, so
      commands that declared their own ``--json`` option get the same error
      document.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import urlparse

import click

JSON_FLAG_KEY = "motet_cli.json"
TRACEBACK_ENV = "MOTET_CLI_TRACEBACK"
JSON_HELP = "Print JSON on stdout; a failure prints {\"ok\": false, \"error\": {...}} and exits non-zero"


class CliError(click.ClickException):
    """A command failure with a kind a machine can branch on.

    ``kind`` is ``api`` (the API answered 4xx/5xx; ``status`` is its code and
    ``details`` the API's error body, with its ``code`` and ``retryable``),
    ``connection`` (the API could not be reached), ``input`` (an argument,
    a value or a file the command could not use), ``auth``, ``not_found``,
    ``tool`` (the tool ran and reported a failure; ``details`` is its answer)
    or ``error``. ``hint`` says what to try.
    """

    def __init__(self, message: str, *, kind: str = "error", status: Optional[int] = None,
                 hint: Optional[str] = None, details: Any = None, exit_code: int = 1) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.hint = hint
        self.details = details
        self.exit_code = exit_code

    def format_message(self) -> str:
        return self.message + (f"\n{self.hint}" if self.hint else "")


def json_option(help: str = JSON_HELP) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """``--json`` as ``as_json``: the command prints its result as JSON."""
    return click.option("--json", "as_json", is_flag=True, help=help)


def json_flag() -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """``--json`` for a command whose output is JSON already: it takes the flag and keeps the failure contract."""
    return click.option("--json", "as_json", is_flag=True, expose_value=False,
                        help="Output is JSON; a failure prints {\"ok\": false, \"error\": {...}} and exits non-zero")


def emit_json(data: Any) -> None:
    """Print one JSON document on stdout."""
    click.echo(json.dumps(data, indent=2, default=str))


def name_value_pairs(values: Iterable[str], option: str, *, allow_empty: bool = True) -> Dict[str, str]:
    """Repeated ``NAME=VALUE`` options as a mapping (a later name wins); a pair with no ``=`` or no name, or with
    no value when ``allow_empty`` is off, is an ``input`` failure."""
    out: Dict[str, str] = {}
    for pair in values:
        name, sep, value = str(pair).partition("=")
        if not sep or not name or (not value and not allow_empty):
            raise CliError(f"{option} {pair!r} is not NAME=VALUE", kind="input")
        out[name] = value
    return out


def wants_json(ctx: Optional[click.Context] = None) -> bool:
    """Whether ``--json`` was on this invocation's command line."""
    ctx = ctx or click.get_current_context(silent=True)
    return bool(ctx is not None and ctx.meta.get(JSON_FLAG_KEY))


def json_requested(args: List[str]) -> bool:
    """``--json`` before any ``--`` in ``args``."""
    for arg in args:
        if arg == "--":
            return False
        if arg == "--json":
            return True
    return False


def error_document(exc: click.ClickException) -> Dict[str, Any]:
    """``{"ok": false, "error": {...}}`` for a failure (``cli_failure`` turns any exception into one)."""
    if isinstance(exc, CliError):
        error: Dict[str, Any] = {"kind": exc.kind, "message": exc.message}
        if exc.status is not None:
            error["status"] = exc.status
        if exc.hint:
            error["hint"] = exc.hint
        if exc.details is not None:
            error["details"] = exc.details
    elif isinstance(exc, click.UsageError):
        error = {"kind": "usage", "message": exc.format_message()}
        if exc.ctx is not None:
            error["hint"] = f"Run '{exc.ctx.command_path} --help' for its options."
    else:
        error = {"kind": "error", "message": exc.format_message()}
    return {"ok": False, "error": error}


def base_url(url: str) -> str:
    """``scheme://host[:port]`` of a URL (``https://h:8000/api/v1/x?y`` -> ``https://h:8000``); empty when it has none."""
    parsed = urlparse(url or "")
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""


def connection_error(exc: BaseException, url: str = "") -> CliError:
    """The ``CliError`` for an API that could not be reached (``url``: any URL on it)."""
    import requests

    where = f" at {base_url(url)}" if base_url(url) else ""
    raw = str(exc)
    if isinstance(exc, requests.exceptions.Timeout):
        return CliError(f"The API{where} did not answer in time", kind="connection", details=raw,
                        hint="Retry, or raise the command's --timeout if it has one.")
    found = re.search(r"\[Errno -?\d+\] ([^'\")\]]+)", raw)
    reason = found.group(1).strip().lower() if found else type(exc).__name__
    return CliError(f"Could not connect to the API{where}: {reason}", kind="connection", details=raw,
                    hint="Make sure the API server is running, or set --api-url / MOTET_API_URL "
                         "(motet setup show prints the current one).")


def cli_failure(exc: BaseException) -> click.ClickException:
    """The ``ClickException`` a command raises for ``exc``: itself, a connection or API error, or ``kind: "error"``."""
    import requests

    if isinstance(exc, click.ClickException):
        return exc
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return connection_error(exc, getattr(getattr(exc, "request", None), "url", "") or "")
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.exceptions.RequestException) and response is not None:
        return CliError(f"API error {response.status_code}: {response.text[:2000]}", kind="api",
                        status=response.status_code)
    if isinstance(exc, (FileNotFoundError, ValueError)):  # a JSONDecodeError is a ValueError
        return CliError(f"{type(exc).__name__}: {exc}", kind="input")
    return CliError(f"{type(exc).__name__}: {exc}")


class MotetGroup(click.Group):
    """The root group: ``--json`` detection and the failure contract for every command."""

    def make_context(self, info_name: Optional[str], args: List[str], parent: Optional[click.Context] = None,
                     **extra: Any) -> click.Context:
        requested = json_requested(list(args))
        ctx = super().make_context(info_name, args, parent=parent, **extra)
        ctx.meta[JSON_FLAG_KEY] = requested
        return ctx

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except (click.exceptions.Exit, click.Abort):
            raise
        except Exception as exc:
            failure = cli_failure(exc)
            if wants_json(ctx):
                emit_json(error_document(failure))
                ctx.exit(failure.exit_code)
            if failure is exc or os.environ.get(TRACEBACK_ENV, "").strip().lower() in ("1", "true", "yes", "on"):
                raise
            raise failure from exc

__all__ = [
    "CliError",
    "base_url",
    "JSON_FLAG_KEY",
    "MotetGroup",
    "cli_failure",
    "connection_error",
    "emit_json",
    "error_document",
    "json_flag",
    "json_option",
    "json_requested",
    "wants_json",
]


def print_sse_frames(response: Any) -> None:
    """Print each frame of a server-sent event stream as ``<id> <event>: <data>`` until it closes (Ctrl+C stops reading)."""
    import click

    entry, event = "", ""
    for line in response.iter_lines(decode_unicode=True):
        if not line or line.startswith(":"):
            continue
        if line.startswith("id:"):
            entry = line[3:].strip()
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            click.echo(f"{entry or '-'} {event}: {line[5:].strip()}")
