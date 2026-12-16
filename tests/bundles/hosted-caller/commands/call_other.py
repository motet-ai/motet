"""
hosted-caller commands: from this bundle's worker, list another bundle's
commands, call one by handle alone and beside one of its own, call its tool,
and keep a note in the bundle's state.
"""
from __future__ import annotations

import os
from typing import Any, Dict, List

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class EchoData(BaseCommandData):
    """Text to return."""

    text: str = Field(default="hello", description="Text to echo")


@motet.command(timeout_seconds=30)
def echo(data: EchoData, motet: MotetContext) -> Dict[str, Any]:
    """Return the text and the worker that ran the command."""
    return {"text": data.text, "worker_bundle": os.environ.get("MOTET_WORKER_BUNDLE_ID", "")}


class CallOtherData(BaseCommandData):
    """Which command and tool of another bundle to call."""

    command: str = Field(default="hosted-demo.format_table", description="Registered name of the command to call")
    tool: str = Field(default="hosted-demo.table_tool", description="Registered name of the tool to call")
    rows: List[List[Any]] = Field(default_factory=lambda: [["x", 1], ["y", 2]], description="Rows passed to both")


@motet.command(timeout_seconds=120)
def call_other(data: CallOtherData, motet: MotetContext) -> Dict[str, Any]:
    """Call another bundle's command and tool from this bundle's worker."""
    other_bundle = data.command.split(".", 1)[0]
    payload = {"rows": data.rows, "headers": ["name", "value"]}

    handle = motet.commands.get(data.command)
    if handle is None:
        return {
            "found": False,
            "worker_bundle": os.environ.get("MOTET_WORKER_BUNDLE_ID", ""),
            "listed": motet.commands.list(bundle_id=other_bundle),
        }

    by_handle = motet.do(handle, data=payload)
    by_name = motet.commands.run(data.command, payload)
    joined = motet.join([(handle, payload), (echo, EchoData(text="own command"))])
    by_tool = motet.tools.execute(data.tool, payload)

    motet.state.set("last_call", {"command": data.command}, scope="namespace")

    return {
        "found": True,
        "worker_bundle": os.environ.get("MOTET_WORKER_BUNDLE_ID", ""),
        "listed": motet.commands.list(bundle_id=other_bundle),
        "handle": {"name": handle.name, "bundle_id": handle.bundle_id, "timeout_seconds": handle.timeout_seconds},
        "by_handle": by_handle,
        "by_name": by_name,
        "joined": joined,
        "by_tool": by_tool,
        "state": motet.state.get("last_call", scope="namespace"),
        # What this worker sees of the tenant's other parts: a bundle worker holds only its own.
        "seen": {
            "agents": sorted(str(a.get("qualified_id") or a.get("agent_id") or "") for a in motet.agents.list())[:12],
            "agent": (motet.agents.get("core.default") or {}).get("qualified_id"),
            "workflows": sorted(str(w) for w in motet.workflows.list())[:12],
            "models": len(motet.models.list()),
            "tools": sorted(name for name in motet.tools.list() if name.startswith(other_bundle + "."))[:12],
        },
    }
