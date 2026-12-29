"""
Motet SDK - Device home: the files a registered device keeps, shared by motet and the device runtime.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``motet device register`` writes a device's home and the device
    runtime (``python -m motet_device --home <dir>``) reads it. One folder
    per device profile, ``~/.motet/devices/<profile>/``, owner-only:

    - ``device.key``: the device's X25519 private key, 32 bytes, mode 0600,
      made on the device and never sent anywhere;
    - ``device.json``: the registration (device id and token, the person
      and organization, the relay's address, the broker's public key, the
      API it was registered with), mode 0600;
    - ``relay-ca.pem``: the CA the relay's TLS is verified with, when the
      stack has its own;
    - ``config.json``: what the person shares (``folders``) and turns on
      (``SWITCHES``: ``exec``, ``clipboard``, ``processes``), whether
      commands run without the OS sandbox (``exec_unsandboxed``), how many
      calls run at once (``max_calls``),
      the environment variable names a command may see beyond
      ``EXEC_ENV_ALWAYS`` (``exec_env``; never ``MOTET_*``), and the
      folders or files a command may read beyond the shared folders and the
      system paths (``exec_read``, absolute paths), the hosts a command may
      reach (``exec_network_hosts``; none, so no network, by default) and
      whether those may be local or private addresses
      (``exec_network_local``), the command patterns the device refuses
      whatever the platform sends (``exec_deny``) and whether a command the
      person approves may run outside the sandbox (``exec_escalation``);
      everything off when absent. The CLI writes it (``save_config``) and
      the runtime reads it (``load_config``);
    - ``runtime.pid`` and ``runtime.log`` while the runtime runs in the
      background;
    - ``link.json``: what the running runtime last said about its link
      (``save_link_state``): ``connecting``, ``connected`` (a relay holds
      it, so the person's agents reach the device), ``linked`` (the
      organization's broker is attached), ``failed`` or ``refused`` with
      the error, since when, and the runtime's pid.

Dependencies:
    - motet_sdk.link.noise: KeyPair (needs the ``link`` extra)

Usage:
    home = device_home("default")
    keys = load_or_create_key(home / KEY_FILE)
    save_registration(home, DeviceRegistration(...))
    registration = load_registration(home)
    config = load_config(home)     # {"folders": [...], "exec": True, ...}
    check_exec_env(["GOPATH"])     # ValueError for a bad name or MOTET_*
    check_exec_read(["~/.pyenv"])  # ["/Users/alice/.pyenv"]; ValueError for a relative path
    check_exec_network_hosts(["GitHub.com", "*.npmjs.org"])   # ["github.com", "*.npmjs.org"]; ValueError for a URL
    check_exec_deny(["git push *"])   # ["git push *"]; ValueError for an empty or multi-line pattern
    exec_warnings(config, platform.system())   # what the person should know about how commands run
    save_link_state(home, LINK_FAILED, error="certificate verify failed")   # the runtime, at each change
    load_link_state(home, pid)     # {"state": "failed", "error": "...", "since": "...", "pid": 4711} or None

Notes:
    - A key or registration file other users can read is refused, not used.
    - ``check_exec_env``, ``check_exec_read``, ``check_exec_network_hosts``
      and ``check_exec_deny`` are the one rule for ``exec_env``,
      ``exec_read``, ``exec_network_hosts`` and ``exec_deny``:
      ``save_config`` and the device runtime's config load both apply them.
      ``exec_deny`` patterns are ``motet_sdk.shell_rules`` patterns. A host is a name (``github.com``), a
      name's subdomains (``*.github.com``, not the name itself) or an IP
      address; ``host_allowed`` is the one rule for whether a requested
      host is listed (``canonical_host`` spells both sides the same way).
    - Commands run in an OS sandbox on ``SANDBOXED_SYSTEMS`` (macOS and
      Linux, built by ``motet_device.sandbox``). ``exec_unsandboxed`` runs
      them without one, on any OS; ``exec_warnings`` is the text ``motet
      device status`` shows for it, for ``exec_network_local``, and for an
      OS whose commands are refused (``no_sandbox_refusal``, the device's
      refusal too).
    - ``path_under`` is the one rule for "this path is one of these folders
      or inside one": the device's folder check, its sandbox and the CLI
      use it.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

KEY_FILE = "device.key"
REGISTRATION_FILE = "device.json"
RELAY_CA_FILE = "relay-ca.pem"
CONFIG_FILE = "config.json"
PID_FILE = "runtime.pid"
LOG_FILE = "runtime.log"
LINK_FILE = "link.json"
# What the runtime says about its link (``link.json``).
LINK_CONNECTING = "connecting"
LINK_CONNECTED = "connected"
LINK_LINKED = "linked"
LINK_FAILED = "failed"
LINK_REFUSED = "refused"
LINK_STATES = (LINK_CONNECTING, LINK_CONNECTED, LINK_LINKED, LINK_FAILED, LINK_REFUSED)
# The states in which the person's agents reach the device.
LINK_UP_STATES = (LINK_CONNECTED, LINK_LINKED)
# What the person turns on, each off until they do.
SWITCHES = ("exec", "clipboard", "processes")
CONFIG_KEYS = ("folders", *SWITCHES, "exec_unsandboxed", "max_calls", "exec_env", "exec_read", "exec_network_hosts",
               "exec_network_local", "exec_deny", "exec_escalation")
# The OSes (platform.system()) whose commands run in a sandbox; elsewhere they are refused unless exec_unsandboxed.
SANDBOXED_SYSTEMS = ("Darwin", "Linux")
UNSANDBOXED_WARNING = "commands run without a sandbox (exec_unsandboxed is on): they can read and write anything you can"
NETWORK_LOCAL_WARNING = ("commands may reach this machine and its local network at the hosts you listed "
                         "(exec_network_local is on)")
# A command starts from an empty environment plus these and the names in ``exec_env``, valued from the runtime's own.
EXEC_ENV_ALWAYS = ("PATH", "HOME", "LANG", "TERM")
# The runtime's own settings (any case); never passed to a command, whatever ``exec_env`` names.
EXEC_ENV_RESERVED_PREFIX = "MOTET_"
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HOST_LABEL = r"[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?"
_HOST_NAME = re.compile(rf"(\*\.)?({_HOST_LABEL}\.)*{_HOST_LABEL}")


@dataclass(frozen=True)
class DeviceRegistration:
    """What registration gave the device (``device.json``)."""

    api_url: str
    device_id: str
    device_token: str
    device_name: str
    principal_id: str
    tenant_id: str
    relay_address: str
    broker_public_key: str


def devices_root() -> Path:
    return Path.home() / ".motet" / "devices"


def device_home(profile: str) -> Path:
    """The home of device profile ``profile`` (not created)."""
    return devices_root() / profile


def _owner_only(path: Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(f"{path} is readable by other users (mode {oct(mode)}); it must be 0600")


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o600)


def load_or_create_key(path: Path) -> Any:
    """The device's key pair at ``path``, made (owner-only) when the file does not exist."""
    from motet_sdk.link.noise import KeyPair

    if path.exists():
        _owner_only(path)
        raw = path.read_bytes()
        if len(raw) != 32:
            raise ValueError(f"{path} does not hold a 32-byte X25519 private key")
        return KeyPair.from_private(raw)
    keys = KeyPair.generate()
    _write_private(path, keys.private)
    return keys


def save_registration(home: Path, registration: DeviceRegistration) -> Path:
    """Write ``device.json`` whole: to a private temporary file, then renamed over the old one."""
    path = home / REGISTRATION_FILE
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    _write_private(staged, json.dumps(asdict(registration), indent=2).encode("utf-8"))
    os.replace(staged, path)
    return path


def save_device_token(home: Path, token: str) -> None:
    """Keep the next device token the relay handed out (the registration's ``device_token``)."""
    save_registration(home, replace(load_registration(home), device_token=token))


def load_registration(home: Path) -> DeviceRegistration:
    """The registration in ``home``.

    Raises:
        FileNotFoundError: The profile is not registered.
    """
    path = home / REGISTRATION_FILE
    _owner_only(path)
    return DeviceRegistration(**json.loads(path.read_text(encoding="utf-8")))


def check_exec_env(names: Iterable[Any]) -> List[str]:
    """``exec_env`` as a list of names; ValueError for a name that is not one, or one of the runtime's ``MOTET_*``."""
    checked = []
    for name in names:
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not an environment variable name")
        if name.upper().startswith(EXEC_ENV_RESERVED_PREFIX):
            raise ValueError(f"{name}: the runtime's own {EXEC_ENV_RESERVED_PREFIX}* settings never reach a command")
        checked.append(name)
    return checked


def check_exec_read(paths: Iterable[Any]) -> List[str]:
    """``exec_read`` as absolute paths (``~`` expanded); ValueError for one that is not a string or not absolute."""
    checked = []
    for raw in paths:
        path = os.path.expanduser(raw) if isinstance(raw, str) else ""
        if not os.path.isabs(path):
            raise ValueError(f"{raw!r} is not an absolute path")
        checked.append(os.path.normpath(path))
    return checked


def check_exec_network_hosts(hosts: Iterable[Any]) -> List[str]:
    """``exec_network_hosts`` as lowercase names (``*.`` for subdomains) or IP addresses, each once; ValueError for one
    that is neither, such as a URL."""
    checked = []
    for raw in hosts:
        host = canonical_host(raw) if isinstance(raw, str) else ""
        if not _HOST_NAME.fullmatch(host):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise ValueError(f"{raw!r} is not a host name (github.com, *.github.com) or an IP address") from None
        checked.append(host)
    return list(dict.fromkeys(checked))


def check_exec_deny(patterns: Iterable[Any]) -> List[str]:
    """``exec_deny`` as command patterns (``motet_sdk.shell_rules``), each once; ValueError for one that is not."""
    from motet_sdk.shell_rules import validate_pattern

    checked = []
    for raw in patterns:
        if not isinstance(raw, str):
            raise ValueError(f"{raw!r} is not a command pattern")
        checked.append(validate_pattern(raw))
    return list(dict.fromkeys(checked))


def canonical_host(host: str) -> str:
    """``host`` as ``exec_network_hosts`` holds it: lowercase, no trailing dot or brackets, an IP address normalized."""
    host = host.strip().lower().rstrip(".").removeprefix("[").removesuffix("]")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host


def host_allowed(host: str, listed: Iterable[str]) -> bool:
    """Whether ``host`` is one of ``listed`` (``exec_network_hosts``): a name itself, a subdomain of a ``*.`` name, or
    the same IP address (never matched by a ``*.`` entry)."""
    host = canonical_host(host)
    try:
        ipaddress.ip_address(host)
        return host in listed
    except ValueError:
        return any(host.endswith(entry[1:]) if entry.startswith("*.") else host == entry for entry in listed)


def path_under(path: str, roots: Iterable[str]) -> bool:
    """Whether ``path`` is one of ``roots`` or inside one (all real, absolute paths)."""
    return any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in roots)


def no_sandbox_refusal(what: str) -> str:
    """Why commands are refused on ``what`` (an OS or a machine) that has no sandbox."""
    return f"commands are refused: they are not sandboxed on {what}; exec_unsandboxed runs them without a sandbox"


def exec_warnings(config: Dict[str, Any], system: str) -> List[str]:
    """What the person should know about how this device runs commands on ``system`` (``platform.system()``)."""
    if not config.get("exec"):
        return []
    if config.get("exec_unsandboxed"):
        return [UNSANDBOXED_WARNING]
    if system not in SANDBOXED_SYSTEMS:
        return [no_sandbox_refusal(system)]
    return [NETWORK_LOCAL_WARNING] if config.get("exec_network_local") and config.get("exec_network_hosts") else []


def load_config(home: Path) -> Dict[str, Any]:
    """What the person shares and turns on (``config.json``); everything off when absent."""
    path = home / CONFIG_FILE
    raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return {key: raw[key] for key in CONFIG_KEYS if key in raw}


def save_link_state(home: Path, state: str, *, error: Optional[str] = None) -> None:
    """Write what the running runtime says about its link (``link.json``), with the time and its pid."""
    if state not in LINK_STATES:
        raise ValueError(f"unknown link state: {state!r}")
    record = {"state": state, "error": error, "pid": os.getpid(),
              "since": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    path = home / LINK_FILE
    scratch = path.with_suffix(".json.tmp")
    scratch.write_text(json.dumps(record), encoding="utf-8")
    os.replace(scratch, path)


def load_link_state(home: Path, pid: Optional[int]) -> Optional[Dict[str, Any]]:
    """What the runtime with this ``pid`` last said about its link; None when it has said nothing yet (or the
    file is another run's, or unreadable)."""
    if pid is None:
        return None
    try:
        record = json.loads((home / LINK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("pid") != pid or record.get("state") not in LINK_STATES:
        return None
    return record


def save_config(home: Path, config: Dict[str, Any]) -> Path:
    unknown = set(config) - set(CONFIG_KEYS)
    if unknown:
        raise ValueError(f"unknown device settings: {sorted(unknown)}")
    check_exec_env(config.get("exec_env") or ())
    check_exec_read(config.get("exec_read") or ())
    check_exec_network_hosts(config.get("exec_network_hosts") or ())
    check_exec_deny(config.get("exec_deny") or ())
    path = home / CONFIG_FILE
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path


__all__ = [
    "CONFIG_FILE", "CONFIG_KEYS", "DeviceRegistration", "EXEC_ENV_ALWAYS", "EXEC_ENV_RESERVED_PREFIX", "KEY_FILE", "LOG_FILE", "NETWORK_LOCAL_WARNING", "PID_FILE",
    "LINK_CONNECTED", "LINK_CONNECTING", "LINK_FAILED", "LINK_FILE", "LINK_LINKED", "LINK_REFUSED", "LINK_STATES",
    "LINK_UP_STATES", "load_link_state", "save_link_state",
    "REGISTRATION_FILE", "RELAY_CA_FILE", "SANDBOXED_SYSTEMS", "SWITCHES", "UNSANDBOXED_WARNING", "check_exec_deny",
    "check_exec_env",
    "canonical_host", "check_exec_network_hosts", "check_exec_read", "host_allowed",
    "device_home", "devices_root", "exec_warnings", "no_sandbox_refusal", "path_under", "load_config", "load_or_create_key", "load_registration", "save_config", "save_device_token",
    "save_registration",
]
