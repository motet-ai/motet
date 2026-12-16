"""
Motet SDK - A bundle secret delivered into one call of a skill's workspace

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A skills bundle's credential is sent by the workspace's proxy as a
    header, so the scripts never hold it. A secret that cannot be a header
    (a database password, a service-account key file) may instead be
    delivered into the sandbox, flagged on the install screen: ``delivery:
    env`` sets one environment variable to the value, ``delivery: file``
    writes the value to a file and sets one variable to its path. It is
    the bundle's own secret only; a person's Lockbox entry is never
    delivered.

    The value is given to one ``exec`` and nothing else. This module is
    the wire and the workspace side of that rule:

    - ``parse_delivered`` reads a request's ``delivered`` rows
      (``[{"name", "delivery", "env", "value"}]``); ``env`` is the variable
      the call reads, the value itself or the file's path;
    - ``env_name_problem`` is the rule for that variable, the same for an
      author (``motet_sdk.exec_config``) and the workspace: an upper-case
      name that is not one the workspace sets itself (its proxy, its CA
      bundle, ``PATH``, ``HOME``, ``MOTET_*``) or one a loader or
      interpreter runs code from (``LD_*``, ``PYTHONPATH``,
      ``NODE_OPTIONS``);
    - ``DeliveredFiles`` writes a call's files into a directory that lives
      in memory only (``tmpfs``), each under a directory of that call's
      own, and removes them when the call ends. ``drop`` removes whatever is
      left, for a quiesce before a snapshot.

Dependencies:
    - os, re, secrets: the files and names

Usage:
    from motet_sdk.process.delivered import DeliveredFiles, parse_delivered

    rows = parse_delivered(header.pop("delivered", None))     # ValueError with the cause
    files = DeliveredFiles("/dev/shm/motet-delivered")
    given = files.give(rows)                                   # env to add, binds, the call's directory
    try:
        ...  # run the call with given.env (and given.binds bound into its view)
    finally:
        files.take_back(given)

Notes:
    - A file is written ``0600`` with ``O_EXCL`` and ``O_NOFOLLOW``, and
      is overwritten with zeros before it is removed.
    - ``DeliveredFiles`` refuses a directory that is not in memory
      (``memory_only``): a value written to a disk can outlive its unlink
      in the disk's blocks and in a snapshot of the disk.
    - With ``bind_root`` (a Firecracker guest, where each call runs in its
      own bubblewrap view) a file is bound read-only into the call's view at
      ``<bind_root>/<name>`` and the variable names that path; without it
      (a Docker workspace, whose calls share the container's files) the
      variable names the file where it is.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
from typing import Any, Callable, Dict, List, NamedTuple, Sequence, Tuple

#: The request header key that carries a call's delivered secrets.
DELIVERED_KEY = "delivered"
DELIVERY_ENV = "env"
DELIVERY_FILE = "file"
DELIVERIES: Tuple[str, ...] = (DELIVERY_ENV, DELIVERY_FILE)
#: At most this many delivered secrets in one call, each at most this long.
MAX_DELIVERED = 16
MAX_VALUE_BYTES = 64 << 10

_NAME = re.compile(r"[a-z0-9][a-z0-9_]{0,63}")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
#: Variables the workspace sets itself (its proxy, its CA bundle, its home) or that make a loader or an
#: interpreter run other code.
RESERVED_ENV = frozenset({
    "PATH", "HOME", "LANG", "PWD", "SHELL", "USER", "TMPDIR", "IFS", "ENV", "BASH_ENV",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS",
    "NODE_USE_ENV_PROXY", "NODE_OPTIONS", "NODE_PATH",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUNBUFFERED",
})
RESERVED_ENV_PREFIXES: Tuple[str, ...] = ("MOTET_", "LD_", "DYLD_")
#: The file systems a delivered file may be written to: memory only.
MEMORY_FS = frozenset({"tmpfs", "ramfs"})


class DeliveryRefused(ValueError):
    """A call's delivered secrets that cannot be given; the message is the cause."""


class Delivered(NamedTuple):
    """One delivered secret of a call: the bundle secret ``name``, how it is given, the variable and the value."""

    name: str
    delivery: str
    env: str
    value: str


class Given(NamedTuple):
    """What a call gets of its delivered secrets: the variables, the files to bind into its view, its directory."""

    env: Dict[str, str]
    binds: Tuple[Tuple[str, str], ...]
    directory: str


def env_name_problem(name: Any) -> str:
    """Why ``name`` cannot be the variable a delivered secret is given in, "" when it can."""
    if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
        return f"{name!r} is not an environment variable name (upper-case letters, digits and _, at most 64)"
    if name in RESERVED_ENV or name.upper() in RESERVED_ENV or name.startswith(RESERVED_ENV_PREFIXES):
        return f"{name} is set by the workspace itself or changes what code runs; name another variable"
    return ""


def parse_delivered(rows: Any) -> List[Delivered]:
    """A request's ``delivered`` rows; [] for none. ``DeliveryRefused`` with the cause for anything it cannot give."""
    if rows is None:
        return []
    if not isinstance(rows, (list, tuple)):
        raise DeliveryRefused("delivered is a list of {name, delivery, env, value}")
    if len(rows) > MAX_DELIVERED:
        raise DeliveryRefused(f"a call is given at most {MAX_DELIVERED} delivered secrets, not {len(rows)}")
    out: List[Delivered] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"name", "delivery", "env", "value"}:
            raise DeliveryRefused("delivered is a list of {name, delivery, env, value}")
        name, delivery, env, value = row.get("name"), row.get("delivery"), row.get("env"), row.get("value")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise DeliveryRefused(f"{name!r} is not a credential name")
        if delivery not in DELIVERIES:
            raise DeliveryRefused(f"credential {name}: delivery is env or file, not {delivery!r}")
        problem = env_name_problem(env)
        if problem:
            raise DeliveryRefused(f"credential {name}: {problem}")
        if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_VALUE_BYTES:
            raise DeliveryRefused(f"credential {name}: its value is text of at most {MAX_VALUE_BYTES} bytes")
        out.append(Delivered(name, str(delivery), str(env), value))
    names = [row.name for row in out]
    variables = [row.env for row in out]
    if len(set(names)) != len(names) or len(set(variables)) != len(variables):
        raise DeliveryRefused("each delivered secret has its own name and its own variable")
    return out


def _mount_fs(path: str, mounts: str = "/proc/self/mountinfo") -> str:
    """The file system type of the mount ``path`` is on, "" when it cannot be read."""
    real = os.path.realpath(path)
    best, kind = "", ""
    try:
        with open(mounts, encoding="utf-8") as handle:
            for line in handle:
                left, _, right = line.partition(" - ")
                fields = left.split()
                if len(fields) < 5 or not right:
                    continue
                point = fields[4].replace("\\040", " ")
                if (real == point or real.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
                    best, kind = point, right.split()[0]
    except OSError:
        return ""
    return kind


def memory_only(path: str) -> bool:
    """Whether ``path`` is on a file system in memory (``tmpfs``, ``ramfs``)."""
    return _mount_fs(path) in MEMORY_FS


def mount_memory(path: str) -> bool:
    """Mount a small ``tmpfs`` at ``path`` (a guest's server runs as root); False when it cannot."""
    try:
        done = subprocess.run(["mount", "-t", "tmpfs", "-o", "size=16m,mode=0700,nosuid,nodev,noexec", "tmpfs", path],
                              capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


class DeliveredFiles:
    """A workspace's place for the files of a call's delivered secrets, in memory, and their removal.

    ``bind_root`` binds each file read-only into the call's view under it
    (a guest's bubblewrap); without it the call reads the file where it is.
    ``in_memory`` and ``make_memory`` decide and make the directory a
    memory-only one (tests pass their own).
    """

    def __init__(self, directory: str, *, bind_root: str = "",
                 in_memory: Callable[[str], bool] = memory_only,
                 make_memory: Callable[[str], bool] = mount_memory) -> None:
        self.directory = directory
        self.bind_root = bind_root.rstrip("/")
        self._in_memory, self._make_memory = in_memory, make_memory
        # The calls whose files are written now (their directories): a quiesce removes what is left.
        self.given: List[str] = []

    def _place(self) -> None:
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        os.chmod(self.directory, 0o700)
        if self._in_memory(self.directory):
            return
        if not (self._make_memory(self.directory) and self._in_memory(self.directory)):
            raise DeliveryRefused("this workspace has no place in memory for a delivered secret's file; "
                                  "the call was not run")

    def give(self, rows: Sequence[Delivered]) -> Given:
        """The call's variables, and its files written (``0600``) under a directory of its own."""
        env: Dict[str, str] = {}
        binds: List[Tuple[str, str]] = []
        files = [row for row in rows if row.delivery == DELIVERY_FILE]
        directory = ""
        if files:
            self._place()
            directory = os.path.join(self.directory, secrets.token_hex(8))
            os.mkdir(directory, 0o700)
            self.given.append(directory)
        try:
            for row in rows:
                if row.delivery == DELIVERY_ENV:
                    env[row.env] = row.value
                    continue
                path = os.path.join(directory, row.name)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(row.value.encode("utf-8"))
                if self.bind_root:
                    seen = f"{self.bind_root}/{row.name}"
                    binds.append((path, seen))
                    env[row.env] = seen
                else:
                    env[row.env] = path
        except OSError as exc:
            self.take_back(Given(env, tuple(binds), directory))
            raise DeliveryRefused(f"could not write a delivered secret's file: {exc}") from exc
        return Given(env, tuple(binds), directory)

    def take_back(self, given: Given) -> None:
        """Remove a call's files: each overwritten with zeros, then its directory."""
        if not given.directory:
            return
        _remove(given.directory)
        if given.directory in self.given:
            self.given.remove(given.directory)

    def drop(self) -> int:
        """Remove every call's files still here (a quiesce: no snapshot holds one); the number of directories."""
        left = list(self.given)
        try:
            left += [os.path.join(self.directory, name) for name in os.listdir(self.directory)
                     if os.path.join(self.directory, name) not in left]
        except OSError:
            pass
        for directory in left:
            _remove(directory)
        self.given.clear()
        return len(left)


def _remove(directory: str) -> None:
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        path = os.path.join(directory, name)
        try:
            size = os.lstat(path).st_size
            if size and os.path.isfile(path) and not os.path.islink(path):
                with open(path, "r+b") as handle:
                    handle.write(b"\0" * size)
                    handle.flush()
        except OSError:
            pass
    shutil.rmtree(directory, ignore_errors=True)


__all__ = [
    "DELIVERED_KEY", "DELIVERIES", "DELIVERY_ENV", "DELIVERY_FILE", "Delivered", "DeliveredFiles", "DeliveryRefused",
    "Given", "MAX_DELIVERED", "MAX_VALUE_BYTES", "RESERVED_ENV", "RESERVED_ENV_PREFIXES", "env_name_problem",
    "memory_only", "mount_memory", "parse_delivered",
]
