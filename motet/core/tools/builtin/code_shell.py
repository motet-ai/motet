"""
Motet - core.code_shell: the agent's own code in the conversation's workspace

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Runs a shell command (``bash -c``) in a workspace on the built-in
    ``code`` stack (Python with ``uv``, Node, git, jq, build tools,
    LibreOffice, Poppler, pandoc). ``workspace: conversation`` is the
    conversation's own workspace, whose ``/scratch`` stays for the
    conversation; ``workspace: fresh`` is a clean one made for this call
    and discarded after it. A call that names neither runs in the
    conversation's workspace when it has a conversation, and in a fresh one
    when it has none. ``input_artifacts`` places files the call may read
    under ``/scratch`` first, and ``output_paths`` keeps files the run
    wrote as the caller's artifacts.

Dependencies:
    - motet.core.execution.workspace_exec: the workspace a call resolves to, and the one exec route
    - motet.core.execution.image_stacks: the ``code`` stack's pinned image
    - motet.core.tools.builtin.shell_common: the input, the run and the result both shells share

Usage:
    run({"command": "python3 -c 'print(1)'"})
    run({"command": "uv run analyse.py data.csv", "input_artifacts": [{"artifact_id": "art_1", "filename": "data.csv"}],
         "output_paths": ["/scratch/report.md"], "workspace": "fresh"})

Notes:
    - The workspace is always derived from the call (its conversation, or
      its command id for a fresh one); the model never passes a key.
    - ``workspace: conversation`` with no conversation is refused with the
      cause.
    - Programmatic callers (a bundle tool reading a test log) get intact
      stdout and stderr; only the model's view of a long capture is clipped.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from motet.core.commands.context import get_motet_context_optional
from motet.core.execution.image_stacks import CODE_STACK, pinned_image_ref
from motet.core.execution.workspace_exec import CONVERSATION, WorkspaceRefused, resolve_workspace

from ..presentation import TAIL_PRESENTATION
from ..protocol import err
from ..registry import ToolRegistry
from .shell_common import (
    RESET_DESCRIPTION,
    ArtifactInput,
    parse_shell_call,
    run_argv,
    shell_argv,
    shell_observation,
)

CODE_SHELL_TOOL = "core.code_shell"


class Params(BaseModel):
    command: str = Field(
        ...,
        description=(
            "Shell command, run with bash -c in /scratch (pipes, &&, redirection and variables work). "
            "No shell startup file is read: set the variables a command needs in the command."
        ),
    )
    workspace: Optional[Literal["conversation", "fresh"]] = Field(
        default=None,
        description=(
            "conversation: this conversation's workspace, whose /scratch files stay for later calls. "
            "fresh: a clean workspace for this call only. Omit for conversation (fresh when there is no conversation)."
        ),
    )
    input_artifacts: List[ArtifactInput] = Field(
        default_factory=list,
        description="Artifacts to place under /scratch before the command runs, each by path or filename.",
    )
    output_paths: List[str] = Field(
        default_factory=list,
        description=(
            "Files under /scratch the command writes that should be kept: after a successful run each is saved as "
            "the user's artifact, kept until they delete it, and returned with its artifact_id. "
            "Files for the user go in /scratch/outputs instead, which keeps them and sends them with your reply."
        ),
    )
    reset: bool = Field(default=False, description=RESET_DESCRIPTION)
    timeout_seconds: Optional[int] = Field(default=None, description="Command timeout in seconds.")
    max_output_bytes: Optional[int] = Field(
        default=None,
        description="Max stdout+stderr kept before truncation (default 1 MiB; at least 1024). Raise for long test logs.",
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    motet = get_motet_context_optional()
    try:
        command, call = parse_shell_call(params)
        workspace = resolve_workspace(
            params.get("workspace"), kept=CONVERSATION, tenant_id=getattr(motet, "tenant_id", None),
            conversation_id=getattr(motet, "conversation_id", None), command_id=getattr(motet, "command_id", None),
            image_stack=CODE_STACK, oci_image_ref=pinned_image_ref(CODE_STACK),
            principal_id=getattr(motet, "principal_id", None),
        )
    except (ValueError, WorkspaceRefused) as exc:
        return err(str(exc))
    return run_argv(motet, workspace, shell_argv(command), call, tool_name=CODE_SHELL_TOOL)


def register(registry: ToolRegistry) -> None:
    registry.register(
        name=CODE_SHELL_TOOL,
        description=(
            "Run a shell command (bash -c) in this conversation's workspace, a sandbox on the code stack "
            "(Python with uv, Node and npm, git, jq, build tools, LibreOffice, Poppler, pandoc). "
            "Use it to write, build, test and run your own code and to process files. Files under /scratch stay for "
            "the rest of the conversation; workspace: \"fresh\" gives a clean one for one call, and reset: true "
            "empties this one first. Bring the user's files in with input_artifacts. Write files for the user into "
            "/scratch/outputs: each file a call writes there is kept and goes to the user with your reply; "
            "output_paths keeps other files without sending them. To read, write or edit one file, or to look at "
            "an image you made, use core.code_file_read, core.code_file_write or core.code_file_edit instead; "
            "search with rg or find here. A process this call leaves running ends with the call: start a server, "
            "watcher or REPL that must keep running with core.code_process instead, and a command that may take over 5 "
            "minutes, since a call is stopped then. When no other agent works in this workspace, run any shorter "
            "command here, or through core.tool_call with wait set to false when you have other work meanwhile: the "
            "result then comes to you when it ends. Only while other agents work here (your task says so, or a "
            "sub-agent you started has not finished), start any command that may take over 30 seconds with "
            "core.code_process: a workspace runs one shell command at a time, so theirs would wait for yours, and a "
            "process holds nobody up. A timing run stays here even then: beside other commands its numbers are off. "
            "Do not use it for an activated "
            "skill's commands: use core.skill_shell instead. When a command needs the user's account for a service "
            "(gh or git says it is not logged in), call core.lockbox_ask with for_code set to true (through "
            "core.tool_call where it is not in your tool list) and never ask the user for a token; the user's "
            "accounts are used only in this conversation's workspace, never in a fresh one. Returns process_status, returncode, stdout and stderr (long output keeps its end), "
            "output_artifacts, and unkept_files: files the command wrote elsewhere, which the user cannot open."
        ),
        func=run,
        tool_schema=Params,
        triggers=[],
        priority=3,
        estimate_tokens=lambda _: 20,
        observation_formatter=shell_observation("code_shell"),
        category="shell",
        presentation={**TAIL_PRESENTATION, "activity": "Running a command in the workspace"},  # verdict last
        keywords=["shell", "bash", "python", "code", "script", "workspace"],
        # Programmatic callers (e.g. a bundle's test runner) need intact
        # stdout/stderr/returncode; context truncation would drop the log.
    )


__all__ = ["CODE_SHELL_TOOL", "register", "run"]
