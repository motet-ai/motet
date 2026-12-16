"""
Motet - Device exec test config: commands sandboxed where this machine can, unsandboxed where it cannot

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    The device tests that run real commands (timeouts, cancels, process
    groups, the environment, the broker's ``core.device_shell``) need a
    config with ``exec`` on. Where this machine's sandbox starts (macOS;
    Linux with a working ``bwrap``) they run inside it, reading this
    Python's install (``exec_read``); where it does not (a CI runner
    without ``bwrap``, or with AppArmor's user-namespace restriction), they
    run with ``exec_unsandboxed``, so what they test still runs.
    ``needs_sandbox`` skips a test that is about the sandbox itself, with
    the sandbox's own reason.

Dependencies:
    - motet_device.sandbox: ``problem`` (whether a sandboxed command starts here)
    - motet_device.config: DeviceConfig

Usage:
    from tests.fixtures.device_exec import exec_config, needs_sandbox

    config = exec_config(folders=(shared,), processes=True)

    @needs_sandbox
    async def test_x() -> None: ...

Notes:
    - ``SANDBOX_PROBLEM`` is probed once, when the module is imported.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from motet_device import sandbox
from motet_device.config import DeviceConfig

SANDBOX_PROBLEM = asyncio.run(sandbox.problem(DeviceConfig(exec=True)))
# This Python and its base install, so a sandboxed command can run sys.executable.
_PYTHON_READ = (Path(sys.prefix), Path(sys.base_prefix))

needs_sandbox = pytest.mark.skipif(SANDBOX_PROBLEM is not None, reason=f"no sandbox here: {SANDBOX_PROBLEM}")


def exec_config(**fields: Any) -> DeviceConfig:
    """A config with ``exec`` on: sandboxed (reading this Python) where the sandbox starts, else unsandboxed."""
    if SANDBOX_PROBLEM is None:
        fields["exec_read"] = (*_PYTHON_READ, *fields.get("exec_read", ()))
    else:
        fields["exec_unsandboxed"] = True
    return DeviceConfig(exec=True, **fields)


__all__ = ["SANDBOX_PROBLEM", "exec_config", "needs_sandbox"]
