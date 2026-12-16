"""
Motet - Taskiq Slim Import Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-30

Description:
    The stand-in for Taskiq's admin middleware keeps ``aiohttp`` out of a
    fresh interpreter that imports ``taskiq``, does nothing once Taskiq is
    loaded, and refuses construction with the reason.

Dependencies:
    - subprocess: a fresh interpreter, since this test process has Taskiq loaded

Usage:
    pytest tests/unit/workers/test_taskiq_slim.py -q

Notes:
    - The subprocess runs the repository's interpreter with the working
      directory on its path, so it imports this checkout's module.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from motet.core.workers.taskiq_slim import (
    ADMIN_MIDDLEWARE_MODULE,
    TaskiqAdminMiddleware,
    stub_taskiq_admin_middleware,
)

_PROBE = """
import json, sys
from motet.core.workers.taskiq_slim import stub_taskiq_admin_middleware, ADMIN_MIDDLEWARE_MODULE
took = stub_taskiq_admin_middleware()
import taskiq
import taskiq.middlewares
print(json.dumps({
    "took": took,
    "aiohttp": "aiohttp" in sys.modules,
    "stubbed": sys.modules[ADMIN_MIDDLEWARE_MODULE].__doc__.startswith("Stand-in"),
    "exported": taskiq.middlewares.TaskiqAdminMiddleware.__module__,
}))
"""


def test_a_fresh_interpreter_imports_taskiq_without_aiohttp():
    out = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    report = json.loads(out.stdout.strip().splitlines()[-1])
    assert report["took"] is True
    assert report["aiohttp"] is False, "taskiq's admin middleware import of aiohttp should be stubbed"
    assert report["stubbed"] is True
    assert report["exported"] == "motet.core.workers.taskiq_slim"


def test_the_stub_is_a_no_op_once_taskiq_is_loaded():
    import taskiq.middlewares  # noqa: F401  (this process has Taskiq loaded)

    assert stub_taskiq_admin_middleware() is False
    assert sys.modules["taskiq.middlewares"].__name__ == "taskiq.middlewares"


def test_constructing_the_stand_in_says_why():
    with pytest.raises(RuntimeError, match="stubbed"):
        TaskiqAdminMiddleware(url="http://admin")
    assert ADMIN_MIDDLEWARE_MODULE == "taskiq.middlewares.taskiq_admin_middleware"
