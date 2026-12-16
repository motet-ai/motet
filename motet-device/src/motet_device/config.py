"""
Motet - Device runtime config: what this machine shares, and how much it runs at once

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The device's own allowlists, kept on the device and enforced by it
    whatever the platform sends: the folders file tools may touch, and
    whether it runs commands, reads and writes the clipboard, or lists and
    stops processes, which of the runtime's environment variables a
    command may see (``exec_env``), what a command may read beyond the
    shared folders and the system paths (``exec_read``), which hosts a
    command may reach (``exec_network_hosts``, through the device's proxy)
    and whether those may be local or private addresses
    (``exec_network_local``), whether commands run without the OS
    sandbox (``exec_unsandboxed``), the command patterns the device refuses
    whatever the platform sends (``exec_deny``), and whether a command the
    person approved may run outside the sandbox (``exec_escalation``).
    Everything is off until the person turns it on; no folder is shared, no
    host is reachable and nothing runs outside the sandbox by default.

    ``exec_environment`` is a command's whole environment: ``PATH``,
    ``HOME``, ``LANG``, ``TERM`` and the ``exec_env`` names, valued from the
    runtime's own environment, never a ``MOTET_*`` variable.

    ``resolve_in_folders`` is the one path check every file tool and the
    exec working directory go through: the real path (symlinks followed)
    must be one of the shared folders or under one.

Dependencies:
    - motet_sdk.link.device_home: the device home's ``config.json``, its
      switches and the ``exec_env``, ``exec_read`` and ``exec_deny`` rules
    - motet_sdk.shell_rules: ``exec_deny`` as rules for the shared matcher
    - pathlib / os (stdlib): the path check

Usage:
    from motet_device.config import DeviceConfig

    config = DeviceConfig.load(Path("~/.motet/devices/default").expanduser())   # the home's config.json
    path = config.resolve_in_folders("/Users/alice/notes/today.md")   # raises Refused outside the folders

Notes:
    - ``config.json`` in the device home (``motet device configure``
      writes it): ``folders`` (list), the switches ``exec``,
      ``clipboard``, ``processes``, ``exec_unsandboxed``,
      ``exec_network_local``, ``exec_escalation`` (booleans), ``max_calls``
      (int), ``exec_env`` (variable names, list), ``exec_read`` (absolute
      paths, list), ``exec_network_hosts`` (host names, ``*.`` names or IP
      addresses, list), ``exec_deny`` (command patterns, list).
    - ``home`` is the device home the config was loaded from; the sandbox
      keeps commands out of it (``motet_device.sandbox``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from motet_sdk.link.device_home import (
    EXEC_ENV_ALWAYS, EXEC_ENV_RESERVED_PREFIX, SWITCHES, check_exec_deny, check_exec_env, check_exec_network_hosts,
    check_exec_read, load_config, path_under,
)
from motet_sdk.shell_rules import CommandRule, Effect

DEFAULT_MAX_CALLS = 4
READ_MAX_BYTES = 4 * 1024 * 1024
EXEC_TIMEOUT_MAX_SECONDS = 600.0
EXEC_OUTPUT_MAX_BYTES = 256 * 1024


class Refused(PermissionError):
    """The device's own allowlists or consent refuse this call."""


@dataclass(frozen=True)
class DeviceConfig:
    """What the person lets this device do."""

    folders: Tuple[Path, ...] = ()
    exec: bool = False
    clipboard: bool = False
    processes: bool = False
    exec_unsandboxed: bool = False
    max_calls: int = DEFAULT_MAX_CALLS
    exec_env: Tuple[str, ...] = ()
    exec_read: Tuple[Path, ...] = ()
    exec_network_hosts: Tuple[str, ...] = ()
    exec_network_local: bool = False
    exec_deny: Tuple[str, ...] = ()
    exec_escalation: bool = False
    home: Optional[Path] = None
    read_max_bytes: int = READ_MAX_BYTES
    exec_timeout_max_seconds: float = EXEC_TIMEOUT_MAX_SECONDS
    exec_output_max_bytes: int = EXEC_OUTPUT_MAX_BYTES
    _real_folders: Tuple[str, ...] = field(default=(), init=False, repr=False, compare=False)
    _real_exec_read: Tuple[str, ...] = field(default=(), init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name, paths in (("_real_folders", self.folders), ("_real_exec_read", self.exec_read)):
            object.__setattr__(self, name, tuple(os.path.realpath(str(Path(p).expanduser())) for p in paths))

    @classmethod
    def from_dict(cls, raw: Dict[str, Any], home: Optional[Path] = None) -> "DeviceConfig":
        """A config from ``config.json``'s keys; a switch it does not name is off; a bad ``exec_env`` name,
        ``exec_read`` path, ``exec_network_hosts`` host or ``exec_deny`` pattern is a ValueError."""
        return cls(
            folders=tuple(Path(str(f)).expanduser() for f in raw.get("folders") or ()),
            max_calls=max(1, int(raw.get("max_calls") or DEFAULT_MAX_CALLS)),
            exec_env=tuple(check_exec_env(raw.get("exec_env") or ())),
            exec_read=tuple(Path(p) for p in check_exec_read(raw.get("exec_read") or ())),
            exec_network_hosts=tuple(check_exec_network_hosts(raw.get("exec_network_hosts") or ())),
            exec_deny=tuple(check_exec_deny(raw.get("exec_deny") or ())),
            home=home,
            exec_unsandboxed=bool(raw.get("exec_unsandboxed", False)),
            exec_network_local=bool(raw.get("exec_network_local", False)),
            exec_escalation=bool(raw.get("exec_escalation", False)),
            **{name: bool(raw.get(name, False)) for name in SWITCHES},
        )

    @classmethod
    def load(cls, home: Path) -> "DeviceConfig":
        """The config of a device home (its ``config.json``), or everything off when there is none."""
        return cls.from_dict(load_config(home), home=home)

    def exec_environment(self) -> Dict[str, str]:
        """A command's environment: ``EXEC_ENV_ALWAYS`` and ``exec_env``, valued from the runtime's own; never ``MOTET_*``."""
        names = (*EXEC_ENV_ALWAYS, *self.exec_env)
        return {name: os.environ[name] for name in names
                if name in os.environ and not name.upper().startswith(EXEC_ENV_RESERVED_PREFIX)}

    def deny_rules(self) -> List[CommandRule]:
        """``exec_deny`` as rules for ``motet_sdk.shell_rules.evaluate``."""
        return [CommandRule(pattern, Effect.DENY, source="this device") for pattern in self.exec_deny]

    def shell_facts(self) -> Dict[str, Any]:
        """How this device runs commands, as ``describe`` reports it (``shell``)."""
        return {"sandboxed": not self.exec_unsandboxed, "escalation": self.exec_escalation,
                "deny": list(self.exec_deny)}

    def shared_folders(self) -> List[str]:
        return list(self._real_folders)

    def readable_extra(self) -> List[str]:
        """The real paths of ``exec_read``."""
        return list(self._real_exec_read)

    def in_folders(self, real_path: str) -> bool:
        return path_under(real_path, self._real_folders)

    def resolve_in_folders(self, path: str) -> Path:
        """The real path of ``path`` when it is a shared folder or under one; Refused otherwise."""
        if not self._real_folders:
            raise Refused("this device shares no folders")
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            raise Refused(f"{path!r} is not an absolute path on this device")
        real = os.path.realpath(str(candidate))
        if not self.in_folders(real):
            raise Refused(f"{path!r} is outside the folders this device shares")
        return Path(real)


__all__ = [
    "DEFAULT_MAX_CALLS",
    "DeviceConfig",
    "EXEC_OUTPUT_MAX_BYTES",
    "EXEC_TIMEOUT_MAX_SECONDS",
    "READ_MAX_BYTES",
    "Refused",
]
