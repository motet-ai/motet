"""
Motet - Console Logging Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    setup_console_logging installs a structlog ConsoleRenderer (wrapped in
    the redacting renderer) whose exception formatter is plain_traceback: an exception renders as a
    standard Python traceback with the event's extra fields, never as a
    Rich box with locals. Debug events named in ``quiet_events`` are left
    off the console; the same event at another level, and every other
    debug event, still print. ``set_console_level`` moves the console's
    level for loggers already used too, and refuses an unknown name.

Dependencies:
    - motet.core.observability.logging.setup_console_logging: the setup
      under test
    - structlog: get_config to read back the processor chain;
      dev.ConsoleRenderer and dev.plain_traceback as the expected renderer

Usage:
    pytest tests/unit/core/observability/test_console_logging.py -q

Notes:
    - Each test reconfigures structlog globally with level DEBUG and reads
      the last processor of the chain; an autouse fixture puts the session's
      structlog configuration and root logging handlers back afterwards, so
      later tests still log the way the rest of the suite expects.
    - The rendered output is checked for the traceback header and for the
      absence of box-drawing characters and a "locals" section.
    - The quiet-events test logs through a PrintLogger on a StringIO.
"""

import io
import logging
import sys
from typing import Iterator

import pytest
import structlog

from motet.core.observability.logging import PER_OPERATION_DEBUG_EVENTS, set_console_level, setup_console_logging
from motet.log_safety import RedactingRenderer


@pytest.fixture(autouse=True)
def _restore_logging_config() -> Iterator[None]:
    saved = structlog.get_config()
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        yield
    finally:
        structlog.configure(**saved)
        root.handlers[:] = handlers
        root.setLevel(level)


def _renderer_after_setup():
    setup_console_logging("DEBUG")
    processors = structlog.get_config()["processors"]
    renderer = processors[-1]
    assert isinstance(renderer, RedactingRenderer)
    assert isinstance(renderer.renderer, structlog.dev.ConsoleRenderer)
    return renderer


def test_setup_console_logging_uses_plain_traceback_formatter() -> None:
    renderer = _renderer_after_setup()
    assert renderer.renderer._exception_formatter is structlog.dev.plain_traceback


def test_setup_console_logging_renders_exception_without_rich_boxes() -> None:
    renderer = _renderer_after_setup()
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        exc_info = sys.exc_info()
    out = renderer(None, "error", {"event": "failed", "level": "error", "exc_info": exc_info, "detail": {"k": 1}})
    assert "RuntimeError: boom" in out
    assert "Traceback (most recent call last)" in out
    assert "│" not in out and "╭" not in out and "locals" not in out
    assert "detail={'k': 1}" in out


def test_quiet_events_leave_only_their_debug_lines_off_the_console() -> None:
    setup_console_logging("DEBUG", quiet_events=PER_OPERATION_DEBUG_EVENTS)
    out = io.StringIO()
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=out))
    log = structlog.get_logger("quiet-test")

    log.debug("envelope_encrypt_bytes_success", context="command_stream")
    log.debug("registry_item_registered", key="core.tool_list")
    log.debug("Tenant key retrieved from cache", tenant_id="acme")
    log.debug("mcp_watcher_polling_wait", seconds=0.5)
    log.warning("registry_item_registered", key="core.tool_list")

    lines = out.getvalue().splitlines()
    assert len(lines) == 2
    assert "mcp_watcher_polling_wait" in lines[0]
    assert "[warning" in lines[1] and "registry_item_registered" in lines[1]


def test_without_quiet_events_every_debug_line_prints() -> None:
    setup_console_logging("DEBUG")
    out = io.StringIO()
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=out))
    structlog.get_logger("quiet-test").debug("envelope_encrypt_bytes_success", context="command_stream")
    assert "envelope_encrypt_bytes_success" in out.getvalue()


def test_set_console_level_reaches_a_logger_already_used() -> None:
    setup_console_logging("DEBUG")
    out = io.StringIO()
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=out), cache_logger_on_first_use=True)
    log = structlog.get_logger("floor-test")
    log.debug("before_debug")
    log.info("before_info")

    set_console_level("warning")
    log.debug("after_debug")
    log.info("after_info")
    log.warning("after_warning")
    log.error("after_error")

    text = out.getvalue()
    assert "before_debug" in text and "before_info" in text
    assert "after_debug" not in text and "after_info" not in text
    assert "after_warning" in text and "after_error" in text
    assert logging.getLogger().level == logging.WARNING


def test_set_console_level_refuses_an_unknown_name_and_setup_clears_it() -> None:
    setup_console_logging("DEBUG")
    with pytest.raises(ValueError):
        set_console_level("loud")
    set_console_level("ERROR")
    setup_console_logging("DEBUG")
    out = io.StringIO()
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=out))
    structlog.get_logger("floor-test").info("printed_again")
    assert "printed_again" in out.getvalue()
