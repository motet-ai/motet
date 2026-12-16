"""
Motet - Valkey gateway: the command table and key extraction

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Which keys a command touches, and whether it reads or writes each one,
    taken from the server's own metadata (``COMMAND`` key specifications)
    rather than a hand-kept list: ``COPY src dst`` reads ``src`` and writes
    ``dst``; ``XREADGROUP ... STREAMS a b 0 0`` reads ``a`` and ``b``;
    ``EVAL script 2 k1 k2`` touches ``k1`` and ``k2``. Container commands
    (``XINFO``, ``OBJECT``, ``CLIENT`` ...) resolve through their
    subcommand. The gateway loads the table once from its upstream at
    start; ``CommandTable.recorded()`` is the table recorded from the Valkey
    the stack runs (``command_info.resp.b64``), which the routing client
    and the unit tests read.

Dependencies:
    - stdlib, plus motet.core.utils.redis_decode (imports nothing from
      motet) for reply text; the raw ``COMMAND`` reply comes from the upstream

Usage:
    table = CommandTable.from_command_reply(parse_value(raw_reply))
    spec = table.lookup([b"COPY", b"a", b"b"])
    spec.keys([b"COPY", b"a", b"b"])   # [(b"a", "read"), (b"b", "write")]
    CommandTable.recorded().lookup([b"GET", b"k"])

Notes:
    - Key positions follow the server's algorithm (begin_search index or
      keyword; find_keys range with lastkey / limit, or keynum).
    - A command absent from the table is unknown; the rules refuse it.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from motet.core.utils.redis_decode import redis_text

READ = "read"
WRITE = "write"
_WRITE_FLAGS = {"RW", "OW", "RM"}


def _as_map(value: Any) -> Dict[str, Any]:
    """A RESP3 map, or a RESP2 flat list of alternating keys and values, as a dict."""
    if isinstance(value, dict):
        return {redis_text(k): v for k, v in value.items()}
    if isinstance(value, list) and len(value) % 2 == 0:
        return {redis_text(value[i]): value[i + 1] for i in range(0, len(value), 2)}
    return {}


@dataclass(frozen=True)
class KeySpec:
    """One key specification: where its keys are and how they are used."""

    access: str  # READ or WRITE
    begin_type: str  # "index" | "keyword" | "unknown"
    index: int = 0
    keyword: str = ""
    startfrom: int = 0
    find_type: str = "range"  # "range" | "keynum" | "unknown"
    lastkey: int = 0
    keystep: int = 1
    limit: int = 0
    keynumidx: int = 0
    firstkey: int = 0

    @classmethod
    def parse(cls, raw: Any) -> "KeySpec":
        spec = _as_map(raw)
        flags = {redis_text(f) for f in (spec.get("flags") or [])}
        access = WRITE if flags & _WRITE_FLAGS else READ
        begin = _as_map(spec.get("begin_search"))
        begin_spec = _as_map(begin.get("spec"))
        find = _as_map(spec.get("find_keys"))
        find_spec = _as_map(find.get("spec"))
        return cls(
            access=access,
            begin_type=redis_text(begin.get("type") or "unknown"),
            index=int(begin_spec.get("index") or 0),
            keyword=redis_text(begin_spec.get("keyword") or "").upper(),
            startfrom=int(begin_spec.get("startfrom") or 0),
            find_type=redis_text(find.get("type") or "unknown"),
            lastkey=int(find_spec.get("lastkey") or 0),
            keystep=int(find_spec.get("keystep") or 1) or 1,
            limit=int(find_spec.get("limit") or 0),
            keynumidx=int(find_spec.get("keynumidx") or 0),
            firstkey=int(find_spec.get("firstkey") or 0),
        )

    def _begin(self, args: Sequence[bytes]) -> Optional[int]:
        argc = len(args)
        if self.begin_type == "index":
            return self.index if 0 < self.index < argc else None
        if self.begin_type == "keyword":
            keyword = self.keyword.encode()
            if self.startfrom >= 0:
                positions = range(self.startfrom, argc)
            else:
                positions = range(argc + self.startfrom, 0, -1)
            for i in positions:
                if 0 < i < argc and args[i].upper() == keyword:
                    return i + 1
            return None
        return None

    def keys(self, args: Sequence[bytes]) -> Optional[List[bytes]]:
        """The keys this spec finds in ``args``; None when the spec is not understood."""
        argc = len(args)
        first = self._begin(args)
        if first is None:
            return [] if self.begin_type in ("index", "keyword") else None
        if self.find_type == "range":
            if self.lastkey >= 0:
                last = first + self.lastkey
            elif self.limit <= 1:
                last = argc + self.lastkey
            else:
                last = first + ((argc - first) // self.limit) + self.lastkey
            last = min(last, argc - 1)
            return [args[i] for i in range(first, last + 1, self.keystep)]
        if self.find_type == "keynum":
            idx = first + self.keynumidx
            if idx >= argc:
                return []
            try:
                count = int(args[idx])
            except ValueError:
                return None
            start = first + self.firstkey
            out = [args[start + n * self.keystep] for n in range(count) if start + n * self.keystep < argc]
            return out
        return None


@dataclass
class CommandSpec:
    """What the gateway knows about one command (or subcommand)."""

    name: str  # lowercase, "xinfo|stream" for a subcommand
    arity: int
    flags: frozenset
    acl_categories: frozenset
    key_specs: Tuple[KeySpec, ...]
    first_key: int = 0
    last_key: int = 0
    step: int = 0
    subcommands: Dict[str, "CommandSpec"] = field(default_factory=dict)

    @property
    def movable(self) -> bool:
        return "movablekeys" in self.flags

    def keys(self, args: Sequence[bytes]) -> Optional[List[Tuple[bytes, str]]]:
        """Each key with its access; None when the keys cannot be determined."""
        found: List[Tuple[bytes, str]] = []
        if self.key_specs:
            for spec in self.key_specs:
                keys = spec.keys(args)
                if keys is None:
                    return None
                found.extend((k, spec.access) for k in keys)
            return found
        if self.movable:
            return None
        if self.first_key <= 0:
            return []
        access = WRITE if "write" in self.flags else READ
        last = self.last_key if self.last_key >= 0 else len(args) + self.last_key
        return [(args[i], access) for i in range(self.first_key, min(last, len(args) - 1) + 1, max(self.step, 1))]


def _spec_from_entry(entry: Any) -> Optional[CommandSpec]:
    if isinstance(entry, dict):
        # Already a map (a client that decoded it); not what the upstream sends.
        return None
    if not isinstance(entry, list) or len(entry) < 6:
        return None
    name = redis_text(entry[0]).lower()
    flags = frozenset(redis_text(f) for f in (entry[2] or []))
    acl = frozenset(redis_text(c).lstrip("@") for c in (entry[6] or [])) if len(entry) > 6 else frozenset()
    key_specs = tuple(KeySpec.parse(s) for s in (entry[8] or [])) if len(entry) > 8 else ()
    spec = CommandSpec(
        name=name, arity=int(entry[1]), flags=flags, acl_categories=acl, key_specs=key_specs,
        first_key=int(entry[3]), last_key=int(entry[4]), step=int(entry[5]),
    )
    if len(entry) > 9 and entry[9]:
        for sub in entry[9]:
            child = _spec_from_entry(sub)
            if child is not None:
                spec.subcommands[child.name.split("|", 1)[-1]] = child
    return spec


class CommandTable:
    """Command name -> CommandSpec, from the upstream's ``COMMAND`` reply."""

    def __init__(self, specs: Dict[str, CommandSpec]) -> None:
        self._specs = specs

    @classmethod
    def from_command_reply(cls, reply: Any) -> "CommandTable":
        specs: Dict[str, CommandSpec] = {}
        for entry in reply or []:
            spec = _spec_from_entry(entry)
            if spec is not None:
                specs[spec.name] = spec
        return cls(specs)

    @classmethod
    def recorded(cls) -> "CommandTable":
        """The ``COMMAND`` table of the Valkey the stack runs (``command_info.resp.b64``, recorded from it)."""
        return _recorded_table()

    def __len__(self) -> int:
        return len(self._specs)

    def lookup(self, args: Sequence[bytes]) -> Optional[CommandSpec]:
        """The spec for this command line (its subcommand where it has them); None if unknown."""
        if not args:
            return None
        spec = self._specs.get(redis_text(args[0]).lower())
        if spec is None:
            return None
        if spec.subcommands:
            if len(args) < 2:
                return spec
            return spec.subcommands.get(redis_text(args[1]).lower())
        return spec


RECORDED_TABLE = Path(__file__).with_name("command_info.resp.b64")


@lru_cache(maxsize=1)
def _recorded_table() -> CommandTable:
    from .resp import parse_value

    return CommandTable.from_command_reply(parse_value(base64.b64decode(RECORDED_TABLE.read_text())))


__all__ = ["READ", "RECORDED_TABLE", "WRITE", "CommandSpec", "CommandTable", "KeySpec"]
