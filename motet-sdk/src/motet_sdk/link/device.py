"""
Motet SDK - The device link interface (device_v1).

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``device_v1.json`` lists every method of the link between a person's
    device and its tenant's device broker seat: direction
    (``broker>device`` or ``device>broker``), request or notification, the
    JSON Schema of params and result, and the named errors. It also holds,
    per device tool, the leaf's arguments (``args.<tool>``) and raw result
    (``result.<tool>``). Both ends validate what they send and receive
    against it, with the bundle process interface's validator.

    The device runs leaf calls only. No method lets it ask the platform for
    anything.

    ``DEVICE_LEAVES`` is the one list of device tools: the leaf names of the
    description's ``tool_name`` enum, each starting ``device_``. The
    platform's tool for a leaf is ``device_tool_name(leaf)``
    (``core.<leaf>``); the runtime's routing table and its tool
    definitions derive from this list.

    ``INTERFACE_VERSION`` is the description's version. A device says it in
    ``ready``, and the broker refuses a device whose version differs, with
    the cause: the person updates ``motet-device``.

Dependencies:
    - motet_sdk.process.interface: the description format and its validator

Usage:
    from motet_sdk.link.device import DEVICE_LEAVES, device_interface, device_tool_name, validate_args

    spec = device_interface()
    problems = validate_args("device_file_read", {"path": "/Users/alice/notes.txt"})   # [] when valid
    device_tool_name("device_shell")                                                   # "core.device_shell"

Notes:
    - Tool names here are the leaf names (``device_file_read``); the
      platform's tool is ``core.<name>``.
    - ``READY_TIMEOUT_SECONDS`` bounds a new link at both ends: the
      handshake and ``ready`` on the device, ``ready`` and the first
      ``describe`` on the broker.
    - Stdlib only (with ``motet_sdk.process.interface``): a worker's boot
      path imports it for its routing table.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Tuple

from motet_sdk.process.interface import Interface, load_interface, validate

INTERFACE_FILE = "device_v1.json"
PROTOCOL_NAME = "motet.device"
PROTOCOL_VERSION = 1

DIRECTION_TO_DEVICE = "broker>device"
DIRECTION_TO_BROKER = "device>broker"

E_PROTOCOL = "motet.device.Protocol"
E_REFUSED = "motet.device.Refused"
E_NOT_FOUND = "motet.device.NotFound"
E_CALL_FAILED = "motet.device.CallFailed"
E_TIMEOUT = "motet.device.Timeout"
E_CANCELLED = "motet.device.Cancelled"
E_BUSY = "motet.device.Busy"

# The platform's tool for a device leaf is core.<leaf>.
DEVICE_TOOL_PREFIX = "core."
# How long a new link has to handshake, say ready and answer its first describe, at either end.
READY_TIMEOUT_SECONDS = 20.0


def interface_path() -> Path:
    return Path(__file__).with_name(INTERFACE_FILE)


@lru_cache(maxsize=1)
def device_interface() -> Interface:
    """The device link description shipped with this SDK, parsed once."""
    return load_interface(interface_path())


def _leaves() -> Tuple[str, ...]:
    return tuple(device_interface().definitions["tool_name"]["enum"])


DEVICE_LEAVES: Tuple[str, ...] = _leaves()
# The device tools' contract version: both ends of a link must speak the same one.
INTERFACE_VERSION: int = device_interface().version


def device_tool_name(leaf: str) -> str:
    """The platform's tool for a device leaf: ``device_shell`` -> ``core.device_shell``."""
    return DEVICE_TOOL_PREFIX + leaf


# Every device tool's name (``core.<leaf>``): what the runtime routes, registers and shows.
DEVICE_TOOL_NAMES: FrozenSet[str] = frozenset(device_tool_name(leaf) for leaf in DEVICE_LEAVES)


def error_code(name: str) -> int:
    """The stable code of a named error of this interface."""
    return int(device_interface().errors[name]["code"])


def error_names_by_code() -> Dict[int, str]:
    return {int(entry["code"]): name for name, entry in device_interface().errors.items()}


def validate_args(tool: str, args: Any) -> List[str]:
    """The problems of a leaf call's arguments; ``["unknown tool ..."]`` for a tool not in the description."""
    schema = device_interface().definitions.get(f"args.{tool}")
    if schema is None:
        return [f"unknown tool {tool!r}"]
    return validate(args, schema, path="args", spec=device_interface())


def validate_leaf_result(tool: str, result: Any) -> List[str]:
    """The problems of a leaf call's result."""
    schema = device_interface().definitions.get(f"result.{tool}")
    if schema is None:
        return [f"unknown tool {tool!r}"]
    return validate(result, schema, path="result", spec=device_interface())


__all__ = [
    "DEVICE_LEAVES",
    "DEVICE_TOOL_NAMES",
    "DEVICE_TOOL_PREFIX",
    "DIRECTION_TO_BROKER",
    "DIRECTION_TO_DEVICE",
    "E_BUSY",
    "E_CALL_FAILED",
    "E_CANCELLED",
    "E_NOT_FOUND",
    "E_PROTOCOL",
    "E_REFUSED",
    "E_TIMEOUT",
    "INTERFACE_FILE",
    "INTERFACE_VERSION",
    "PROTOCOL_NAME",
    "PROTOCOL_VERSION",
    "READY_TIMEOUT_SECONDS",
    "device_interface",
    "device_tool_name",
    "error_code",
    "error_names_by_code",
    "interface_path",
    "validate_args",
    "validate_leaf_result",
]
