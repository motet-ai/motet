"""
Motet - Device command rules tests: what the device itself refuses, escalation, and its notices

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    The device enforces two things of its own, whatever the platform sends:
    its deny list (``exec_deny``, held with the shared matcher) and whether
    a command the person approved may run outside the sandbox
    (``exec_escalation``). ``describe`` reports both, and whether commands
    run sandboxed, so the platform asks and refuses as the device would.
    ``notify`` shows a desktop notice, with the text as arguments, never as
    script.

Dependencies:
    - motet_device.leaves / runtime / notices / config
    - tests.fixtures.device_exec: a config with exec on, sandboxed where the sandbox starts

Usage:
    pytest tests/unit/device/test_device_command_rules.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

from motet_device.config import DeviceConfig, Refused
from motet_device.leaves import run_leaf
from motet_device.notices import notifier_argv
from tests.fixtures.device_exec import exec_config


async def test_the_devices_deny_list_refuses_a_matching_subcommand_whatever_was_sent(tmp_path: Path) -> None:
    config = exec_config(folders=(tmp_path,), exec_deny=("git push *", "curl *"))
    with pytest.raises(Refused, match="this device refuses 'git push origin main': its deny list has 'git push \\*'"):
        await run_leaf("device_shell", {"command": "true && git push origin main"}, config)
    with pytest.raises(Refused, match="curl"):
        await run_leaf("device_shell", {"command": "echo $(curl https://x)", "escalate": True}, config)
    ran = await run_leaf("device_shell", {"command": "echo fine"}, config)
    assert ran["exit_code"] == 0 and ran["stdout"].strip() == "fine"


async def test_an_escalation_runs_outside_the_sandbox_only_while_the_device_allows_it(tmp_path: Path) -> None:
    off = exec_config(folders=(tmp_path,))
    with pytest.raises(Refused, match="exec_escalation is off"):
        await run_leaf("device_shell", {"command": "echo out", "escalate": True, "reason": "docker"}, off)
    on = exec_config(folders=(tmp_path,), exec_escalation=True)
    ran = await run_leaf("device_shell", {"command": "echo out", "escalate": True, "reason": "docker"}, on)
    assert ran["exit_code"] == 0 and ran["stdout"].strip() == "out"


def test_describe_reports_how_the_device_runs_commands() -> None:
    config = DeviceConfig.from_dict({"exec": True, "exec_deny": ["rm -rf *"], "exec_escalation": True})
    assert config.shell_facts() == {"sandboxed": True, "escalation": True, "deny": ["rm -rf *"]}
    assert DeviceConfig.from_dict({"exec_unsandboxed": True}).shell_facts()["sandboxed"] is False
    with pytest.raises(ValueError):
        DeviceConfig.from_dict({"exec_deny": [""]})


def test_a_notice_passes_its_text_as_arguments() -> None:
    title, body = 'Motet "approve"', "run `rm -rf /` now; $(id)"
    mac = notifier_argv(title, body, system="Darwin")
    assert mac is not None and mac[0] == "/usr/bin/osascript" and mac[-2:] == [title, body]
    assert all(title not in part and body not in part for part in mac[:-2])
    assert notifier_argv(title, body, system="Windows") is None
