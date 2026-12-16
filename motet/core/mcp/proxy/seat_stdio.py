"""
Motet - The command an MCP server seat starts its server with

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``ServerCommand`` is how an MCP server seat
    (``motet.core.seat.mcp_server``) starts its server's process: the
    command, arguments and working directory of the installed version,
    which the seat's owner sends in its ``spawn``. ``spawn_digest`` is the
    digest of a command and the environment it runs with, by which a seat
    tells the server it already runs from one it must start again.

Dependencies:
    - hashlib / json: the digest of a canonical rendering

Usage:
    from motet.core.mcp.proxy.seat_stdio import ServerCommand, spawn_digest

    command = ServerCommand(command="npx", args=["@playwright/mcp"])
    digest = spawn_digest({"TOKEN": "..."}, command)

Notes:
    - Only the server's own environment is digested (its configured env
      plus its credentials), never the owner's process environment.
    - A seat keeps the server it runs for a ``spawn`` with the same digest
      and replaces it for any other, so a credential refresh or another
      version starts the server again.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class ServerCommand:
    """How the seat starts the service's child: the owner's catalog stanza for it."""

    command: str
    args: List[str] = field(default_factory=list)
    working_dir: Optional[str] = None

    def to_header(self) -> Dict[str, Any]:
        return {"command": self.command, "args": [str(a) for a in self.args], "working_dir": self.working_dir}

    @classmethod
    def from_header(cls, raw: Any) -> "ServerCommand":
        """The command a header (or a catalog stanza) carries; raises ``ValueError`` when it is malformed."""
        if not isinstance(raw, dict):
            raise ValueError(f"a server command is an object, not {type(raw).__name__}")
        command, args, working_dir = raw.get("command"), raw.get("args") or [], raw.get("working_dir")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("a server command names no executable")
        if not isinstance(args, list):
            raise ValueError("a server command's args are a list")
        return cls(command=command, args=[str(a) for a in args], working_dir=str(working_dir) if working_dir else None)


def spawn_digest(env: Dict[str, str], command: ServerCommand) -> str:
    """The digest of what a child is started with: an attach re-links only to a child started the same way."""
    canonical = json.dumps({"command": command.to_header(), "env": {str(k): str(v) for k, v in env.items()}},
                           sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


__all__ = ["ServerCommand", "spawn_digest"]
