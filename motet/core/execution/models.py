"""
Motet - Workspace execution models

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Pydantic models for one command in a workspace seat: the
    ``ExecutionRequest`` the owning worker sends over the seat link's
    ``exec`` request and the ``ExecutionResult`` it gets back. An
    ``ExecutionInputFile`` is one file frame on the link, for every request
    (``exec``, ``read``, ``write``): ``if_absent`` and ``expect_sha256`` say
    when the seat writes it (the workspace file tools' writes and edits).

Dependencies:
    - pydantic: request/result validation and file frames

Usage:
    from motet.core.execution.models import ExecutionInputFile, ExecutionRequest

    request = ExecutionRequest(
        argv=["bash", "--norc", "-c", "python job.py"],
        cwd="/scratch",
        input_files=[ExecutionInputFile(path="/scratch/job.py", content=b"print(1)\n")],
    )
    # workspace_seat_client.exec_in_seat(seat, request) -> ExecutionResult

Notes:
    - ``run_in_workspace`` (``workspace_exec``) builds the request; callers
      outside this package use it rather than these models directly.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class ExecutionInputFile(BaseModel):
    """One file frame on the workspace seat link."""

    path: str = Field(
        ...,
        description="Absolute path inside the workspace",
    )
    content: bytes = Field(
        ...,
        description="Exact bytes of the file",
    )
    mode: int = Field(
        default=0o600,
        ge=0,
        le=0o777,
        description="POSIX mode bits to apply when the file is written",
    )
    if_absent: bool = Field(
        default=False,
        description="Write only when no file is at ``path``; one already there is left as it is",
    )
    expect_sha256: str = Field(
        default="",
        description="Write only over a file whose bytes still hash to this hex digest; empty writes regardless",
    )


class ExecutionRequest(BaseModel):
    """One argv to run in a workspace seat (no shell unless the argv names one)."""

    argv: List[str] = Field(
        ...,
        description="Executable and arguments only (no shell invocation)",
    )
    cwd: str = Field(
        ...,
        description="Working directory inside the workspace, under /scratch",
    )
    timeout_seconds: Optional[int] = Field(
        default=None,
        ge=1,
        description="Hard timeout in seconds; None is 300",
    )
    max_output_bytes: int = Field(
        default=1_048_576,
        ge=1024,
        description="Max combined stdout+stderr capture before truncation",
    )
    correlation_id: Optional[str] = Field(default=None, description="Trace / command correlation")
    network: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "A skill's network policy for the call, {\"mode\": \"none\" | \"hosts\" | \"open\", \"hosts\": [...]}; "
            "None runs it with the workspace's own network"
        ),
    )
    input_files: List[ExecutionInputFile] = Field(
        default_factory=list,
        description="Files the seat places (under the working directory) before argv runs",
    )
    list_written: bool = Field(
        default=False,
        description="Ask the seat for the files under /scratch the argv wrote (left out when it timed out)",
    )


class ScratchUsage(BaseModel):
    """A workspace's ``/scratch`` use, as its link reports it with every answer."""

    used_bytes: int = Field(..., description="Bytes the volume uses")
    total_bytes: int = Field(..., description="Bytes the volume holds: what it uses plus what a command may still write")

    @property
    def used_fraction(self) -> float:
        return self.used_bytes / self.total_bytes if self.total_bytes > 0 else 0.0


class ExecutionResult(BaseModel):
    """The outcome of one command in a workspace seat."""

    exit_code: int = Field(..., description="Process exit code, or -1 if not started")
    stdout: str = Field(default="", description="Captured stdout (possibly truncated)")
    stderr: str = Field(default="", description="Captured stderr (possibly truncated)")
    timed_out: bool = Field(default=False, description="True if killed by timeout")
    stopped_at_call_limit: bool = Field(
        default=False,
        description="The kill was at the time limit of the call that sent the command, before the command's own timeout",
    )
    waited_s: float = Field(default=0.0, description="Seconds the command waited for its turn in the workspace")
    killed_for: Optional[Literal["memory", "disk"]] = Field(
        default=None,
        description=(
            "Why the workspace killed the command: memory (past the workspace's memory) or disk (/scratch past "
            "its limit on a volume with no quota)"
        ),
    )
    killed_note: str = Field(default="", description="The cause of a kill in words, naming the limit")
    network_refused: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Requests the workspace's proxy refused while the command ran, host, port and reason each: a "
                    "destination a skill's network policy does not allow, or a request to a service a person's "
                    "account is sent to that the account's access level or its credential does not allow",
    )
    credential_rejected: List[str] = Field(
        default_factory=list,
        description=(
            "The Lockbox entries the workspace's proxy added to a request that the service answered 401 to while "
            "the command ran, by entry id"
        ),
    )
    scratch: Optional[ScratchUsage] = Field(
        default=None, description="/scratch's used and total bytes after the command, as the workspace reported them",
    )
    stdout_truncated: bool = Field(default=False, description="stdout exceeded capture policy")
    stderr_truncated: bool = Field(default=False, description="stderr exceeded capture policy")
    backend: str = Field(
        default="workspace-seat",
        description="Where the command ran (workspace-seat)",
    )
    backend_ref: Optional[str] = Field(
        default=None,
        description="The workspace seat's id, for support",
    )
    error: Optional[str] = Field(
        default=None,
        description="Link or seat error; no process ran if set",
    )
    output_files: List[ExecutionInputFile] = Field(
        default_factory=list,
        description="Files the seat collected from the call's output directory, for the caller to store",
    )
    written_files: List[str] = Field(
        default_factory=list,
        description=(
            "Files under /scratch the argv wrote, newest first, when the request asked (none after a timeout); "
            "hidden names and package trees are left out"
        ),
    )
    written_truncated: bool = Field(default=False, description="The seat's written listing stopped short")


__all__ = ["ExecutionInputFile", "ExecutionRequest", "ExecutionResult"]
