"""
Motet - Loop Watchdog Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    Unit tests for the Taskiq loop-lag watchdog: running-command stack,
    stall log, and process-pool allowlist.

Dependencies:
    - pytest
    - motet.core.workers.loop_watchdog
"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

from motet.core.workers import loop_watchdog as lw


def setup_function() -> None:
    lw.stop_loop_watchdog()
    with lw._state_lock:
        lw._command_stack.clear()
        lw._stall_open = False
        lw._last_beat_s = 0.0
        lw._loop_ident = None


def test_is_watchdog_loop_thread_matches_ident() -> None:
    with lw._state_lock:
        lw._loop_ident = threading.get_ident()
    assert lw.is_watchdog_loop_thread() is True
    with lw._state_lock:
        lw._loop_ident = threading.get_ident() + 1
    assert lw.is_watchdog_loop_thread() is False


def test_push_pop_running_command() -> None:
    token = lw.push_running_command(command_type="acme.scrape", command_id="c1")
    snap = lw.snapshot_running_command()
    assert snap is not None
    assert snap["command_type"] == "acme.scrape"
    assert snap["command_id"] == "c1"
    lw.pop_running_command(token)
    assert lw.snapshot_running_command() is None


def test_nested_command_stack() -> None:
    parent = lw.push_running_command(command_type="core.agent_turn", command_id="parent")
    child = lw.push_running_command(
        command_type="core.tool_execution", command_id="child"
    )
    snap = lw.snapshot_running_command()
    assert snap is not None
    assert snap["command_id"] == "child"
    lw.pop_running_command(child)
    snap = lw.snapshot_running_command()
    assert snap is not None
    assert snap["command_id"] == "parent"
    lw.pop_running_command(parent)


def test_interleaved_pop_keeps_other_entries() -> None:
    """A parked parent finishing must not pop a later command's entry."""
    first = lw.push_running_command(command_type="acme.first", command_id="a")
    second = lw.push_running_command(command_type="acme.second", command_id="b")
    # First command resumes from its park and finishes while second is live.
    lw.pop_running_command(first)
    snap = lw.snapshot_running_command()
    assert snap is not None
    assert snap["command_id"] == "b"
    lw.pop_running_command(second)
    assert lw.snapshot_running_command() is None
    # Double pop is a no-op.
    lw.pop_running_command(second)
    assert lw.snapshot_running_command() is None


def test_check_stall_logs_warning() -> None:
    token = lw.push_running_command(command_type="acme.scrape", command_id="c1")
    with lw._state_lock:
        lw._loop_ident = 1
        lw._last_beat_s = time.monotonic() - 2.0
        lw._stall_open = False
    with (
        patch.object(lw, "_format_loop_stack", return_value=("requests/sessions.py:589", "scrape.py:12 in fetch")),
        patch.object(lw, "_threshold_seconds", return_value=0.2),
        patch.object(lw.logger, "warning") as warn,
    ):
        lw._check_stall()
        warn.assert_called_once()
        assert warn.call_args.args[0] == "command_blocked_loop"
        assert warn.call_args.kwargs["command"] == "acme.scrape"
        assert warn.call_args.kwargs["command_id"] == "c1"
        # The line of the application's own code the loop is in, beside the stack that ends in a library.
        assert warn.call_args.kwargs["caller"] == "scrape.py:12 in fetch"
    lw.pop_running_command(token)


def test_check_stall_process_allowlist_is_debug() -> None:
    token = lw.push_running_command(
        command_type="core.heavy",
        command_id="c1",
        preferred_pool_type="process",
    )
    with lw._state_lock:
        lw._loop_ident = 1
        lw._last_beat_s = time.monotonic() - 2.0
        lw._stall_open = False
    with (
        patch.object(lw, "_format_loop_stack", return_value=("cpu.py:1", "")),
        patch.object(lw, "_threshold_seconds", return_value=0.2),
        patch.object(lw.logger, "warning") as warn,
        patch.object(lw.logger, "debug") as debug,
    ):
        lw._check_stall()
        warn.assert_not_called()
        debug.assert_called_once()
        assert debug.call_args.args[0] == "command_blocked_loop_process_allowlist"
    lw.pop_running_command(token)


def test_a_stalls_caller_is_the_application_line_under_the_librarys_frames() -> None:
    """A stall inside a blocking call ends in the library's frames; ``caller`` names whose call it is."""
    from motet.core.workers.loop_blocking import app_site

    # This thread's own stack: a test file, none of Motet's code, so there is a stack and no caller.
    stack, caller = lw._format_loop_stack(threading.get_ident())
    assert "test_loop_watchdog.py" in stack and caller == ""
    # Innermost first, as the watchdog reads them: the library, the files that pass a call along, then whose it is.
    frames = [("/venv/site-packages/redis/connection.py", 600, "read_response"),
              ("/app/motet/core/distributed/plane_router.py", 480, "_call"),
              ("/app/motet/core/bundles/bundle_registry.py", 1067, "shared_seen"),
              ("/app/motet/core/distributed/seats/tenant.py", 2431, "_ensure_shared_bundles")]
    assert app_site(frames) == ("bundle_registry.py:1067 in shared_seen",
                                "tenant.py:2431 in _ensure_shared_bundles")
    assert app_site(frames[:2]) == ("", "")
