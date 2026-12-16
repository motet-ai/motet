"""
Motet - Log Safety Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    No log line shows a traceback's local variables or a URL's password.
    An exception is raised in a frame whose local holds a Valkey URL with a
    password, and also with that URL in the exception's message, then
    logged through each real configuration: a fresh process that only
    imported ``motet`` (structlog unconfigured, stdlib ``basicConfig``),
    ``setup_logging`` (JSON), ``setup_console_logging``, and structlog's
    built-in default after ``reset_defaults``. The rendered output keeps the
    frames, the exception type and the URL's user and host, and contains
    neither the password nor a long prefix of it.

Dependencies:
    - motet.log_safety: redact_secrets, install, the redacting renderer
    - motet.core.observability.logging: setup_logging, setup_console_logging
    - structlog: the chains under test and their traceback formatters
    - subprocess: the fresh-process check

Usage:
    pytest tests/unit/core/observability/test_log_safety.py -q

Notes:
    - An autouse fixture puts structlog's configuration, the root handlers
      and the log record factory back after each test.
    - The source scan keeps ``structlog.configure(processors=...)`` inside the
      two modules that end their chains in ``RedactingRenderer``, and keeps
      ``ConsoleRenderer`` and locals-capable formatters out of the rest of
      ``motet/`` and the SDK.
"""

import ast
import io
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterator

import pytest
import structlog

import motet.log_safety as log_safety
from motet.core.observability.logging import setup_console_logging, setup_logging
from motet.log_safety import RedactingRenderer, redact_secrets

REPO = Path(__file__).resolve().parents[4]

# Not a real credential: a long, unmistakable value whose prefix is checked too.
PASSWORD = "Zq8vTEST0b6f1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2"
URL = f"redis://fleet-nowake%3Aexample-tenant:{PASSWORD}@10.99.0.1:6390/0"


def _assert_clean(out: str) -> None:
    assert PASSWORD not in out
    assert PASSWORD[:12] not in out
    assert "fleet-nowake%3Aexample-tenant:***@10.99.0.1:6390" in out


def _raise_with_url_in_a_local() -> None:
    connection_url = URL  # noqa: F841 - what a Rich frame's variables panel would show
    pool_kwargs = {"url": URL, "password": PASSWORD}  # noqa: F841
    raise ConnectionRefusedError(111, "Connection refused")


def _raise_with_url_in_the_message() -> None:
    raise ConnectionError(f"Error connecting to {URL}")


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    saved = structlog.get_config()
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    factory = logging.getLogRecordFactory()
    try:
        yield
    finally:
        structlog.configure(**saved)
        root.handlers[:] = handlers
        root.setLevel(level)
        logging.setLogRecordFactory(factory)


def _log_both_through_structlog(out: io.StringIO) -> str:
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=out))
    log = structlog.get_logger("log-safety-test")
    for raiser in (_raise_with_url_in_a_local, _raise_with_url_in_the_message):
        try:
            raiser()
        except Exception:
            log.exception("audit_ingest_failed", target=URL, nested={"urls": [URL]})
    return out.getvalue()


def _assert_frames_kept(out: str) -> None:
    assert "Traceback (most recent call last)" in out
    assert "_raise_with_url_in_a_local" in out and "_raise_with_url_in_the_message" in out
    assert "ConnectionRefusedError" in out and "ConnectionError: Error connecting to" in out
    assert "connection_url" not in out and "pool_kwargs" not in out  # no locals
    assert "╭" not in out and "│" not in out


# ---------------------------------------------------------------------------
# redact_secrets


@pytest.mark.parametrize(
    "text, expected",
    [
        ("redis://u:pw@h:6379/0", "redis://u:***@h:6379/0"),
        ("rediss://:pw@h:6380", "rediss://:***@h:6380"),
        ("postgresql+asyncpg://motet:pw@db:5432/motet", "postgresql+asyncpg://motet:***@db:5432/motet"),
        ("https://user:p%40ss@example.com/x?y=1", "https://user:***@example.com/x?y=1"),
        ("http://user:p@ss@example.com/", "http://user:***@example.com/"),
        ("url='redis://u:pw@h/0', other='amqp://a:b@q/'", "url='redis://u:***@h/0', other='amqp://a:***@q/'"),
        ("redis://h:6379/0 mail me@example.com", "redis://h:6379/0 mail me@example.com"),
        ("http://user@example.com/", "http://user@example.com/"),
        ("https://example.com:8443/path?a=b@c", "https://example.com:8443/path?a=b@c"),
        ("no url here", "no url here"),
    ],
)
def test_redact_secrets(text: str, expected: str) -> None:
    assert redact_secrets(text) == expected


# ---------------------------------------------------------------------------
# Formatters never show locals


def test_structlog_traceback_formatters_never_show_locals() -> None:
    for name in ("rich_traceback", "rich_monochrome_traceback", "default_exception_formatter"):
        formatter = getattr(structlog.dev, name, None)
        if hasattr(formatter, "show_locals"):
            assert formatter.show_locals is False, name
    transformer = structlog.processors.dict_tracebacks.format_exception
    assert transformer.show_locals is False


def test_motet_chains_end_in_a_redacting_plain_traceback_renderer() -> None:
    for chain in (log_safety.default_processors(),):
        last = chain[-1]
        assert isinstance(last, RedactingRenderer)
        assert last.renderer._exception_formatter is structlog.dev.plain_traceback
    setup_console_logging("DEBUG")
    last = structlog.get_config()["processors"][-1]
    assert isinstance(last, RedactingRenderer)
    assert last.renderer._exception_formatter is structlog.dev.plain_traceback
    setup_logging("INFO")
    chain = structlog.get_config()["processors"]
    assert isinstance(chain[-1], RedactingRenderer)
    assert structlog.processors.format_exc_info in chain


# ---------------------------------------------------------------------------
# Each real configuration


def test_fresh_process_that_imported_motet_logs_no_password() -> None:
    # The platform worker's case: nothing but ``import motet`` before logging.
    script = f"""
import logging, sys
import motet  # noqa: F401
import structlog
sys.path.insert(0, {str(Path(__file__).parent)!r})
from test_log_safety import _raise_with_url_in_a_local, _raise_with_url_in_the_message, URL
logging.basicConfig(stream=sys.stdout, format="%(levelname)s %(name)s %(message)s")
log = structlog.get_logger("ingest")
for raiser in (_raise_with_url_in_a_local, _raise_with_url_in_the_message):
    try:
        raiser()
    except Exception:
        log.exception("audit_ingest_failed", target=URL)
        logging.getLogger("redis.connection").exception("connect to %s failed", URL)
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "motet-sdk" / "src")]),
           "COLUMNS": "200"}
    done = subprocess.run([sys.executable, "-c", script], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    _assert_clean(out)
    _assert_frames_kept(out)
    assert out.count("Traceback (most recent call last)") == 4


def test_setup_logging_json_has_frames_and_no_password() -> None:
    setup_logging("INFO")
    out = _log_both_through_structlog(io.StringIO())
    _assert_clean(out)
    assert '"exception": "Traceback (most recent call last)' in out
    assert "_raise_with_url_in_a_local" in out and "connection_url" not in out


def test_setup_console_logging_has_frames_and_no_password() -> None:
    setup_console_logging("DEBUG")
    out = _log_both_through_structlog(io.StringIO())
    _assert_clean(out)
    _assert_frames_kept(out)


def test_structlog_builtin_default_after_reset_shows_no_locals() -> None:
    # A later reset_defaults brings back structlog's own chain; its default
    # formatter is the instance install() switched off locals.
    structlog.reset_defaults()
    out = io.StringIO()
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=out))
    try:
        _raise_with_url_in_a_local()
    except Exception:
        structlog.get_logger("reset").exception("failed")
    text = out.getvalue()
    assert "ConnectionRefusedError" in text
    # Rich still prints each frame's source lines; its variables panel is titled "locals".
    assert "─ locals ─" not in text
    assert PASSWORD not in text and PASSWORD[:12] not in text
    # install() puts the redacting chain back.
    log_safety.install()
    assert isinstance(structlog.get_config()["processors"][-1], RedactingRenderer)


def test_install_wraps_a_chain_configured_before_it() -> None:
    structlog.configure(processors=[structlog.processors.KeyValueRenderer()])
    log_safety.install()
    log_safety.install()
    chain = structlog.get_config()["processors"]
    assert isinstance(chain[-1], RedactingRenderer)
    assert not isinstance(chain[-1].renderer, RedactingRenderer)


def test_stdlib_records_redact_message_exception_and_never_print_bad_args() -> None:
    log_safety.install()
    out = io.StringIO()
    logger = logging.getLogger("log-safety-stdlib")
    handler = logging.StreamHandler(out)
    logger.addHandler(handler)
    logger.propagate = False
    try:
        for raiser in (_raise_with_url_in_a_local, _raise_with_url_in_the_message):
            try:
                raiser()
            except Exception:
                logger.exception("connect to %s failed", URL)
        logger.error("bad template %d", URL)
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    text = out.getvalue()
    _assert_clean(text)
    assert "_raise_with_url_in_a_local" in text and "connection_url" not in text
    assert "(log arguments not formatted: TypeError)" in text
    assert text.count("Traceback (most recent call last)") == 2


def test_uncaught_exception_hook_redacts(capsys: pytest.CaptureFixture) -> None:
    try:
        _raise_with_url_in_the_message()
    except Exception:
        log_safety._excepthook(*sys.exc_info())
    err = capsys.readouterr().err
    _assert_clean(err)
    assert "_raise_with_url_in_the_message" in err


# ---------------------------------------------------------------------------
# Source: no chain or formatter that could bypass the above


def _calls(path: Path) -> Iterator[ast.Call]:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Call):
            yield node


def _name(func: ast.AST) -> str:
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def test_source_keeps_locals_and_unredacted_chains_out() -> None:
    chain_owners = {REPO / "motet" / "log_safety.py", REPO / "motet" / "core" / "observability" / "logging.py"}
    sources = [*sorted((REPO / "motet").rglob("*.py")), *sorted((REPO / "motet-sdk" / "src").rglob("*.py"))]
    problems = []
    for path in sources:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO)
        for marker in ("show_locals=True", "rich.traceback", "RichHandler", "dict_tracebacks",
                       "ExceptionDictTransformer", "RichTracebackFormatter("):
            if marker in text and path.name != "log_safety.py":
                problems.append(f"{rel}: {marker}")
        if "structlog" not in text:
            continue
        for call in _calls(path):
            keywords = {k.arg for k in call.keywords}
            if _name(call.func) == "configure" and "processors" in keywords and path not in chain_owners:
                if "motet-sdk" not in str(rel):
                    problems.append(f"{rel}:{call.lineno}: structlog.configure(processors=...) outside the redacting chains")
            if (_name(call.func) == "ConsoleRenderer" and "exception_formatter" not in keywords
                    and path.name != "log_safety.py"):
                problems.append(f"{rel}:{call.lineno}: ConsoleRenderer without exception_formatter")
    assert problems == []
