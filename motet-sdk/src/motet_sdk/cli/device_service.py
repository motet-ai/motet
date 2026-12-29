"""
Motet SDK - Device login item: start a device's runtime at login, through the OS's own service manager

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``motet device start --at-login`` hands a device's runtime to the
    person's own service manager, so it starts each time they log in and
    starts again if it crashes: a launchd agent on macOS
    (``~/Library/LaunchAgents/dev.motet.device.<profile>.plist``) and a
    systemd user unit on Linux
    (``~/.config/systemd/user/motet-device-<profile>.service``). This
    module writes and removes that one file and tells the service manager
    about it. The runtime writes its own pid and log in the device home
    either way, so ``motet device status``, ``logs`` and ``stop`` work the
    same for a device started at login.

Dependencies:
    - plistlib, subprocess: the launchd agent and the ``launchctl`` /
      ``systemctl --user`` calls
    - click: the failure a person reads

Usage:
    if supported():
        install("default", argv=[sys.executable, "-m", "motet_device", "--home", str(home)], log=home / "runtime.log")
    installed("default")     # True
    restart("default")       # after a changed config.json
    remove("default")        # stops it and deletes the file; True when there was one

Notes:
    - The runtime started at login has the login session's environment, not
      a terminal's. ``install`` writes the ``PATH`` and ``LANG`` of the
      shell it ran in into the login item, so commands find the same
      programs; any other variable a command is allowed to see
      (``exec_env``) is not set there.
    - The service manager starts it again ``RESTART_DELAY_SECONDS`` after it
      ends any way but a stop (a crash, a kill). A device home it cannot use
      ends the runtime with code 2: systemd leaves it down, launchd tries it
      again at that pace until ``motet device stop`` or ``revoke`` removes
      the login item.
    - Other systems have no login item: ``supported`` is False and
      ``install`` refuses.
"""

from __future__ import annotations

import os
import platform
import plistlib
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import List, Sequence

import click

LABEL_PREFIX = "dev.motet.device."
UNIT_PREFIX = "motet-device-"
SERVICE_TIMEOUT_SECONDS = 30
# How long the service manager waits before it starts a runtime that ended badly again.
RESTART_DELAY_SECONDS = 30
UNLOAD_WAIT_SECONDS = 10.0
# The environment a login item's runtime gets from the shell that installed it.
CARRIED_ENV = ("PATH", "LANG")
_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# launchctl's "no such service" answers to bootout: nothing was loaded.
_LAUNCHCTL_NOT_LOADED = (3, 36, 113)


def supported() -> bool:
    """This OS has a login item motet writes (macOS, Linux)."""
    return platform.system() in ("Darwin", "Linux")


def _checked_profile(profile: str) -> str:
    if not _PROFILE_NAME.fullmatch(profile):
        raise click.ClickException(f"device profile {profile!r} cannot start at login: use letters, digits, '.', "
                                   "'_' and '-' in its name")
    return profile


def label(profile: str) -> str:
    """The launchd label of a profile's login item."""
    return f"{LABEL_PREFIX}{_checked_profile(profile)}"


def unit(profile: str) -> str:
    """The systemd user unit of a profile's login item."""
    return f"{UNIT_PREFIX}{_checked_profile(profile)}.service"


def service_path(profile: str) -> Path:
    """The file that makes a profile's device start at login (it may not exist)."""
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{label(profile)}.plist"
    return Path.home() / ".config" / "systemd" / "user" / unit(profile)


def installed(profile: str) -> bool:
    """The profile's device starts at login."""
    return supported() and _PROFILE_NAME.fullmatch(profile) is not None and service_path(profile).exists()


def _call(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=SERVICE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise click.ClickException(f"{argv[0]} did not run: {exc}") from None


def _run(argv: Sequence[str], *, ok: Sequence[int] = (0,)) -> None:
    done = _call(argv)
    if done.returncode not in ok:
        said = (done.stderr or done.stdout or "").strip()
        raise click.ClickException(f"{' '.join(argv)} failed (code {done.returncode}): {said}")


def _launchd_unload(profile: str) -> None:
    """Take the agent out of launchd and wait until it is gone: a bootstrap right behind a bootout is refused."""
    target = f"{_domain()}/{label(profile)}"
    _run(["launchctl", "bootout", target], ok=(0, *_LAUNCHCTL_NOT_LOADED))
    deadline = time.monotonic() + UNLOAD_WAIT_SECONDS
    while _call(["launchctl", "print", target]).returncode == 0:
        if time.monotonic() >= deadline:
            raise click.ClickException(f"launchd still holds {target} after {UNLOAD_WAIT_SECONDS:.0f} s")
        time.sleep(0.2)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _carried_env() -> dict:
    return {name: os.environ[name] for name in CARRIED_ENV if os.environ.get(name)}


def _launchd_plist(profile: str, argv: List[str], log: Path) -> bytes:
    return plistlib.dumps({
        "Label": label(profile),
        "ProgramArguments": argv,
        "RunAtLoad": True,
        # Again after any exit but a clean one (a stop): launchd's "Crashed" leaves out a killed process.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": RESTART_DELAY_SECONDS,
        "ProcessType": "Background",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": _carried_env(),
    })


def _systemd_unit(profile: str, argv: List[str], log: Path) -> str:
    env = "".join(f"Environment={shlex.quote(f'{name}={value}')}\n" for name, value in _carried_env().items())
    return (
        "[Unit]\n"
        f"Description=Motet device ({profile})\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        f"ExecStart={' '.join(shlex.quote(part) for part in argv)}\n"
        "Restart=on-failure\n"
        f"RestartSec={RESTART_DELAY_SECONDS}\n"
        "RestartPreventExitStatus=2\n"
        f"StandardOutput=append:{log}\n"
        f"StandardError=append:{log}\n"
        f"{env}"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install(profile: str, *, argv: List[str], log: Path) -> Path:
    """Write the profile's login item and start the runtime through it; the file written.

    Raises:
        click.ClickException: This OS has none, or its service manager refused.
    """
    if not supported():
        raise click.ClickException("starting at login is available on macOS and Linux")
    path = service_path(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    if platform.system() == "Darwin":
        _launchd_unload(profile)
        path.write_bytes(_launchd_plist(profile, argv, log))
        _run(["launchctl", "bootstrap", _domain(), str(path)])
    else:
        path.write_text(_systemd_unit(profile, argv, log), encoding="utf-8")
        _run(["systemctl", "--user", "daemon-reload"])
        _run(["systemctl", "--user", "enable", "--now", unit(profile)])
    return path


def restart(profile: str) -> None:
    """Start the installed login item's runtime again (after a changed ``config.json``, or when it is down)."""
    if platform.system() == "Darwin":
        # Out and in again, not kickstart: it also works when the agent is on disk but not loaded.
        _launchd_unload(profile)
        _run(["launchctl", "bootstrap", _domain(), str(service_path(profile))])
    else:
        _run(["systemctl", "--user", "restart", unit(profile)])


def remove(profile: str) -> bool:
    """Stop the profile's login item and delete its file; True when there was one."""
    if not installed(profile):
        return False
    path = service_path(profile)
    if platform.system() == "Darwin":
        _launchd_unload(profile)
        path.unlink(missing_ok=True)
    else:
        _run(["systemctl", "--user", "disable", "--now", unit(profile)])
        path.unlink(missing_ok=True)
        _run(["systemctl", "--user", "daemon-reload"])
    return True


__all__ = ["CARRIED_ENV", "install", "installed", "label", "remove", "restart", "service_path", "supported", "unit"]
