"""
Motet - Bundle Process Spawner Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    A bundle process is forked on one long-lived thread. bwrap's
    ``--die-with-parent`` (``PR_SET_PDEATHSIG``) kills the sandbox when the
    thread that forked it exits; a reload runs on a registry notice's thread
    and a crash restart on the acceptor's, so a process forked there was
    killed at once (seen on a dev Firecracker seat: every process after a
    code-only publish's reload died with SIGKILL right after it connected).
    Covered: every launch forks on the spawner thread, whichever thread asks;
    a failure to start reaches the caller; and, on Linux, a child that sets
    a parent-death signal outlives the short-lived thread that launched it.

Dependencies:
    - motet.core.bundles.process.launcher: _popen and the spawner

Usage:
    pytest tests/unit/bundles/process/test_launcher_spawner.py -q
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any, Dict, List

import pytest

from motet.core.bundles.process import launcher

pytestmark = pytest.mark.unit


def test_every_launch_forks_on_the_spawner_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    forked_on: List[str] = []

    class _Popen:
        def __init__(self, argv: List[str], **_: Any) -> None:
            forked_on.append(threading.current_thread().name)
            self.pid = 4242
            self.stderr = None

        def poll(self) -> None:
            return None

    monkeypatch.setattr(launcher.subprocess, "Popen", _Popen)
    launched: Dict[str, Any] = {}

    def from_a_short_thread(n: int) -> None:
        launched[n] = launcher._popen(["true"], {}, log=lambda _l: None)

    threads = [threading.Thread(target=from_a_short_thread, args=(n,), name=f"notice-{n}") for n in range(3)]
    for thread in threads:
        thread.start()
        thread.join(5)
    launcher._popen(["true"], {}, log=lambda _l: None)
    assert forked_on == ["bundle-process-spawner"] * 4
    assert all(item.pid == 4242 for item in launched.values())


def test_a_failure_to_start_reaches_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: Any, **_k: Any) -> None:
        raise FileNotFoundError("bwrap")

    monkeypatch.setattr(launcher.subprocess, "Popen", refuse)
    with pytest.raises(FileNotFoundError, match="bwrap"):
        launcher._popen(["bwrap"], {}, log=lambda _l: None)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux's")
def test_a_child_with_a_parent_death_signal_outlives_the_thread_that_asked() -> None:
    # The child does what bwrap's --die-with-parent does: SIGKILL when its parent thread exits.
    code = "import ctypes, time; ctypes.CDLL(None).prctl(1, 9); print('up', flush=True); time.sleep(30)"
    launched: Dict[str, Any] = {}

    def ask() -> None:
        child = launcher._popen([sys.executable, "-c", code], {}, log=lambda _l: None)
        launched["child"] = child
        # Stay until the child has set its signal, as a notice's thread does while it waits for the ready.
        assert child.process.stdout is None
        time.sleep(1.0)

    asker = threading.Thread(target=ask, name="notice")
    asker.start()
    asker.join(5)
    child = launched["child"]
    try:
        time.sleep(1.0)  # the asking thread is gone; a child forked on it would be dead by now
        assert child.alive(), f"exit {child.exit_code()}"
    finally:
        child.stop(grace=1.0)
