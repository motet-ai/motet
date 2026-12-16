"""
Motet SDK - What a bundle needs to run: its manifest's resources.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A bundle's ``manifest.yaml`` may state what it needs to run at all:

    .. code-block:: yaml

        resources:
          min_size: medium   # the smallest size class it works in
          max_seats: 2       # tools only: how many seats may run it at once (default 1)

    An organization installs it at that class or larger and, for a ``tools``
    bundle that opts in, on up to ``max_seats`` seats. This module holds the
    rules: which classes each type may name, what lint says about a
    manifest, what publish caps for a publisher other than the platform,
    and ``declared_resources``, the pair a bundle's catalog carries.

    An ``mcp`` bundle's ``server.yaml`` and a ``tools`` or ``skills``
    bundle's ``config/exec.yaml`` may also say ``x-seat: {size_class: ...}``;
    it is read as the bundle's ``min_size`` when the manifest names none.

Dependencies:
    - motet_sdk.bundle_types: where ``server.yaml`` and ``config/exec.yaml`` live, reading them, the manifest's type

Usage:
    from motet_sdk.seat_resources import declared_resources, resources_problems

    resources_problems(manifest, files)   # [] when the resources are well formed
    declared_resources(manifest, files)   # {"min_size": "medium", "max_seats": 2}

Notes:
    - Size classes are the platform's ``small`` (512 MiB), ``medium``
      (1 GiB), ``large`` (2 GiB) and ``xlarge`` (3 GiB). ``xsmall`` is the
      platform's own and no bundle's.
    - An MCP server and a skill's workspace run in ``small`` to ``large``;
      a ``tools`` bundle in ``medium`` to ``xlarge`` (its runtime alone needs
      about half of ``small``). An ``app`` bundle has no runtime.
    - ``CLASS_MEMORY_MIB``, ``BUNDLE_RUNTIME_RESERVE_MIB`` and
      ``bundle_process_memory_mib`` are the platform's numbers: its seat
      roles read them from here, and ``motet bundle run`` limits a bundle
      process with them.
    - Publish caps a publisher other than the platform at ``large`` and
      ``PUBLISHER_MAX_SEATS`` seats (``publisher_cap_problem``); the
      platform may name ``xlarge``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from motet_sdk.bundle_types import EXEC_FILES, SERVER_FILES, TYPE_MCP, declared_type, parse_yaml

RESOURCES_KEY = "resources"
MIN_SIZE_KEY = "min_size"
MAX_SEATS_KEY = "max_seats"
SEAT_KEY = "x-seat"
SIZE_CLASS_KEY = "size_class"

# Smallest first.
PACKAGE_SIZE_CLASSES: Tuple[str, ...] = ("small", "medium", "large", "xlarge")
PLATFORM_ONLY_CLASSES: Tuple[str, ...] = ("xsmall",)
# The classes a bundle of each type may run in.
TYPE_SIZE_CLASSES: Dict[str, Tuple[str, ...]] = {
    "tools": ("medium", "large", "xlarge"),
    "skills": ("small", "medium", "large"),
    "mcp": ("small", "medium", "large"),
}
# The class a bundle of each type runs in when nothing larger is asked for.
TYPE_DEFAULT_SIZE: Dict[str, str] = {"tools": "medium", "skills": "small", "mcp": "small"}
PUBLISHER_MAX_SIZE = "large"
PLATFORM_MAX_SIZE = "xlarge"
PUBLISHER_MAX_SEATS = 4
DEFAULT_MAX_SEATS = 1
# Each class's memory, and what a bundle seat keeps of it for the runtime beside the bundle process: the process
# may use the class less this (at least 256 MiB). The runtime's seat roles take these numbers from here.
CLASS_MEMORY_MIB: Dict[str, int] = {"xsmall": 256, "small": 512, "medium": 1024, "large": 2048, "xlarge": 3072}
BUNDLE_RUNTIME_RESERVE_MIB = 512


def bundle_process_memory_mib(size_class: str) -> int:
    """The memory a bundle process may use on a seat of ``size_class`` (``medium`` when it names none)."""
    return max(CLASS_MEMORY_MIB.get(size_class or "medium", CLASS_MEMORY_MIB["medium"]) - BUNDLE_RUNTIME_RESERVE_MIB, 256)


def size_rank(size_class: str) -> int:
    """A package class's place, smallest first; -1 for a name that is not one."""
    return PACKAGE_SIZE_CLASSES.index(size_class) if size_class in PACKAGE_SIZE_CLASSES else -1


def larger_class(first: str, second: str) -> str:
    """The larger of two package classes ("" counts as smaller than any)."""
    return first if size_rank(first) >= size_rank(second) else second


def x_seat_size_class(files: Mapping[str, Any], bundle_type: str) -> str:
    """The ``x-seat.size_class`` an ``mcp`` bundle's server.yaml or another bundle's config/exec.yaml names; "" for none."""
    paths = SERVER_FILES if bundle_type == TYPE_MCP else EXEC_FILES
    path = next((p for p in paths if p in files), "")
    loaded = parse_yaml(files[path]) if path else None
    seat = loaded.get(SEAT_KEY) if isinstance(loaded, Mapping) else None
    size = seat.get(SIZE_CLASS_KEY) if isinstance(seat, Mapping) else None
    return str(size).strip() if isinstance(size, str) else ""


def _declared(manifest: Any) -> Tuple[Any, Any, bool]:
    """(min_size, max_seats, whether ``resources`` is a mapping or absent) as written."""
    raw = manifest.get(RESOURCES_KEY) if isinstance(manifest, Mapping) else None
    if raw is None:
        return None, None, True
    if not isinstance(raw, Mapping):
        return None, None, False
    return raw.get(MIN_SIZE_KEY), raw.get(MAX_SEATS_KEY), True


def resources_problems(manifest: Any, files: Mapping[str, Any]) -> List[str]:
    """What is wrong with a manifest's ``resources`` (and an ``x-seat.size_class`` read as its minimum); [] when nothing is."""
    kind = declared_type(manifest)
    min_size, max_seats, shaped = _declared(manifest)
    if not shaped:
        return [f"{RESOURCES_KEY} must be a mapping, e.g. {{{MIN_SIZE_KEY}: medium, {MAX_SEATS_KEY}: 2}}"]
    raw = manifest.get(RESOURCES_KEY) if isinstance(manifest, Mapping) else None
    problems: List[str] = []
    if isinstance(raw, Mapping):
        unknown = sorted(str(k) for k in raw if k not in (MIN_SIZE_KEY, MAX_SEATS_KEY))
        if unknown:
            problems.append(f"{RESOURCES_KEY} takes {MIN_SIZE_KEY} and {MAX_SEATS_KEY}, not {', '.join(unknown)}")
    if kind == "app" and (min_size is not None or max_seats is not None):
        return problems + [f"an app bundle has no runtime, so it declares no {MIN_SIZE_KEY} or {MAX_SEATS_KEY}"]
    allowed = TYPE_SIZE_CLASSES.get(kind, PACKAGE_SIZE_CLASSES)
    for source, size in ((f"{RESOURCES_KEY}.{MIN_SIZE_KEY}", min_size),
                         (f"{SEAT_KEY}.{SIZE_CLASS_KEY}", x_seat_size_class(files, kind) or None)):
        if size is None:
            continue
        if size in PLATFORM_ONLY_CLASSES:
            problems.append(f"{source} {size!r} is the platform's own class; a bundle runs in "
                            f"{', '.join(allowed)}")
        elif size not in allowed:
            what = f"{'an' if kind in ('mcp', 'app') else 'a'} {kind} bundle" if kind in TYPE_SIZE_CLASSES else "a bundle"
            problems.append(f"{source} must be one of {', '.join(allowed)} for {what}, not {size!r}")
    x_seat = x_seat_size_class(files, kind)
    if min_size is not None and x_seat and x_seat != min_size:
        problems.append(f"{RESOURCES_KEY}.{MIN_SIZE_KEY} is {min_size!r} and {SEAT_KEY}.{SIZE_CLASS_KEY} is "
                        f"{x_seat!r}; name the minimum once, in {RESOURCES_KEY}.{MIN_SIZE_KEY}")
    if max_seats is not None:
        if kind != "tools":
            problems.append(f"{MAX_SEATS_KEY} is for a tools bundle, whose code may run on several seats at once")
        elif isinstance(max_seats, bool) or not isinstance(max_seats, int) or max_seats < 1:
            problems.append(f"{RESOURCES_KEY}.{MAX_SEATS_KEY} must be a whole number of seats, 1 or more")
    return problems


def declared_resources(manifest: Any, files: Mapping[str, Any]) -> Dict[str, Any]:
    """The resources a bundle's catalog carries: ``min_size`` (its own, else its ``x-seat.size_class``; "" for none) and, for a tools bundle, ``max_seats``.

    Read leniently: lint (``resources_problems``) refuses what is wrong, so
    a value this cannot read is left out.
    """
    kind = declared_type(manifest)
    if kind not in TYPE_SIZE_CLASSES:
        return {}
    min_size, max_seats, _ = _declared(manifest)
    size = str(min_size) if isinstance(min_size, str) else x_seat_size_class(files, kind)
    out: Dict[str, Any] = {MIN_SIZE_KEY: size if size in TYPE_SIZE_CLASSES[kind] else ""}
    if kind == "tools":
        seats = max_seats if isinstance(max_seats, int) and not isinstance(max_seats, bool) and max_seats >= 1 else None
        out[MAX_SEATS_KEY] = seats or DEFAULT_MAX_SEATS
    return out


def default_size(bundle_type: str, min_size: str = "") -> str:
    """The class a bundle runs in with no install setting: the larger of its type's default and its ``min_size``."""
    return larger_class(TYPE_DEFAULT_SIZE.get(bundle_type, ""), min_size or "")


def publisher_cap_problem(resources: Optional[Mapping[str, Any]], *, platform: bool) -> str:
    """Why publish refuses a bundle's resources from this publisher; "" when it does not.

    A publisher other than the platform names ``min_size`` up to ``large``
    and ``max_seats`` up to ``PUBLISHER_MAX_SEATS``; the platform up to
    ``xlarge`` and the same seats.
    """
    resources = resources or {}
    ceiling = PLATFORM_MAX_SIZE if platform else PUBLISHER_MAX_SIZE
    size = str(resources.get(MIN_SIZE_KEY) or "")
    if size and size_rank(size) > size_rank(ceiling):
        return f"{RESOURCES_KEY}.{MIN_SIZE_KEY} {size!r} is above {ceiling!r}, the largest a publisher may ask for"
    seats = resources.get(MAX_SEATS_KEY)
    if isinstance(seats, int) and seats > PUBLISHER_MAX_SEATS:
        return f"{RESOURCES_KEY}.{MAX_SEATS_KEY} {seats} is above {PUBLISHER_MAX_SEATS}, the most a publisher may ask for"
    return ""


__all__ = [
    "SEAT_KEY", "SIZE_CLASS_KEY", "BUNDLE_RUNTIME_RESERVE_MIB", "CLASS_MEMORY_MIB", "bundle_process_memory_mib", "DEFAULT_MAX_SEATS", "MAX_SEATS_KEY", "MIN_SIZE_KEY", "PACKAGE_SIZE_CLASSES", "PLATFORM_MAX_SIZE",
    "PLATFORM_ONLY_CLASSES", "PUBLISHER_MAX_SEATS", "PUBLISHER_MAX_SIZE", "RESOURCES_KEY", "TYPE_DEFAULT_SIZE",
    "TYPE_SIZE_CLASSES", "declared_resources", "default_size", "larger_class", "publisher_cap_problem",
    "resources_problems", "size_rank", "x_seat_size_class",
]
