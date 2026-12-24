"""
Motet SDK - Data models for bundle authors.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Bundle authors subclass BaseCommandData for command inputs, use
    CommandError/CommandMetadata when building or handling responses,
    catch CommandExecutionError / GatherExecutionError / ApplyExecutionError from
    composition helpers, use IdentityContext to carry principal identity,
    read ArtifactMetadata from motet.artifact_store, read Fact, StoreResult
    and ForgetResult from motet.memory, and ConversationSearchResult (with
    OlderSearch) from motet.conversations.search.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime as _dt
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


@dataclass(frozen=True)
class IdentityContext:
    """Immutable principal identity carrier.

    Carries ``tenant_id``, ``project_id``, and ``principal_id`` through nested
    command composition. The runtime's own
    ``motet.core.workers.invoker_context.IdentityContext`` has the same three
    fields; a bundle process uses this one.

    Bundle tools that need identity use ``resolve_current_identity()`` which
    returns an instance of this type.
    """

    tenant_id: str
    project_id: str
    principal_id: str


class BaseCommandData(BaseModel):
    """
    Base class for command data payloads.

    Subclass this for your command's input model. The runtime may extend
    this with additional fields (e.g. conversation_history, reasoning_context);
    at minimum your subclass can define only the fields your command needs.
    """

    conversation_history: Optional[List[Any]] = Field(
        default=None,
        description="Optional list of prior conversation messages for context.",
    )
    reasoning_task: Optional[Any] = Field(
        default=None,
        description="Optional reasoning task payload (command-dependent).",
    )
    reasoning_context: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional structured context for reasoning/execution.",
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional metadata (e.g. source, trace).",
    )

    model_config = ConfigDict(extra="allow")


class ArtifactMetadata(BaseModel):
    """What ``motet.artifact_store`` reports about a stored artifact.

    ``kind`` is a string such as ``"user_upload"``, ``"tool_artifact"`` or
    ``"derived_text"``. ``metadata`` is the artifact's own metadata bag
    (tags, filename, conversation id and whatever the writer added).
    """

    model_config = ConfigDict(extra="allow")

    id: str = Field(description="Unique artifact ID")
    kind: str = Field(default="unknown", description="Type of artifact")
    content_type: str = Field(description="MIME type of the payload")
    payload_format: str = Field(default="envelope", description="How the payload is stored: 'envelope' or 'raw'")
    bytes: int = Field(description="Size of the payload in bytes")
    checksum_sha256: str = Field(description="SHA256 checksum of the payload")
    created_at: float = Field(description="Unix timestamp of creation")
    expires_at: Optional[float] = Field(default=None, description="Unix timestamp of expiry, when a TTL was set")
    source_artifact_id: Optional[str] = Field(default=None, description="The artifact this one was derived from")
    tenant_id: Optional[str] = Field(default=None, description="Tenant that owns the artifact")
    principal_id: Optional[str] = Field(default=None, description="User that owns the artifact")
    project_id: Optional[str] = Field(default=None, description="The project inside the organization that owns the artifact")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Custom metadata bag")


FactKindName = Literal["preference", "profile", "instruction", "plan", "event", "knowledge"]
FactSourceName = Literal["user_stated", "user_confirmed", "admin", "tool_result", "inferred", "bundle"]
FactOwner = Literal["you", "organization"]
FactStatus = Literal["current", "held", "superseded"]


class Fact(BaseModel):
    """One fact from ``motet.memory``: a sentence about the person or the project, with where it came from.

    ``owner`` is ``"you"`` for the person's own fact and ``"organization"``
    for a project fact (every person in the project has it). ``status`` is
    ``"current"``; ``"held"`` while it waits for review (it contradicts a
    current fact, or a project fact waits for an admin) and is not used as
    true; ``"superseded"`` once a newer fact replaced it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(..., description="Fact id; pass it to forget(memory_ids=[...])")
    text: str = Field(..., description="The fact, one sentence (a person's fact is written to them)")
    kind: FactKindName = Field(..., description="preference, profile, instruction, plan, event or knowledge")
    subject: Optional[str] = Field(None, description="What it is about, normalized (e.g. 'home city'); a newer "
                                                     "fact with the same subject supersedes it")
    source: FactSourceName = Field(..., description="user_stated, user_confirmed, admin, tool_result, inferred, "
                                                    "or bundle (a bundle wrote it)")
    owner: FactOwner = Field(..., description="'you' for the person's fact, 'organization' for a project fact")
    bundle: Optional[str] = Field(None, description="The bundle that wrote it, for source 'bundle'; else None")
    status: FactStatus = Field(..., description="current, held (waiting for review, not used as true) or "
                                                "superseded")
    conflicts_with: List[str] = Field(default_factory=list, description="Ids of the current facts a held fact "
                                                                        "contradicts")
    valid_from: datetime = Field(..., description="When the fact became true")
    valid_to: Optional[datetime] = Field(None, description="When it stopped being true (superseded)")
    superseded_by: Optional[str] = Field(None, description="Id of the fact that replaced it")
    relevance: Optional[float] = Field(None, ge=0.0, le=1.0, description=(
        "How well it matched the query, 0 to 1, for ordering only: compare it within one result, never "
        "across calls or against a fixed threshold. None when nothing was matched (recall without a query)"))


class FactRef(BaseModel):
    """A fact named by id and text: one a store superseded or a forget deleted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(..., description="Fact id")
    text: str = Field(..., description="The fact's text")


class StoreResult(BaseModel):
    """What ``motet.memory.store`` did.

    ``stored`` is False when the text was already a current fact:
    ``duplicate_of`` and ``id`` name it and nothing new was written. A
    ``status`` of ``"held"`` means the fact was kept for review and is not
    used as true until it is confirmed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(..., description="The fact's id (the existing fact's, for a duplicate)")
    stored: bool = Field(..., description="True when a new fact was written")
    status: Literal["current", "held"] = Field(..., description="current, or held for review")
    superseded: List[FactRef] = Field(default_factory=list, description="Facts it replaced (kept, with an end date)")
    duplicate_of: Optional[str] = Field(None, description="Set when the text was already a current fact: its id")


class ForgetResult(BaseModel):
    """What ``motet.memory.forget`` deleted, or what it could have.

    ``forgotten`` are the facts the call selected, ``cascaded`` the older
    facts they had superseded, deleted with them. When a ``description`` or
    ``subject`` matched nothing, ``candidates`` holds the closest current
    facts, best first; forget one by passing its id.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    forgotten: List[FactRef] = Field(default_factory=list, description="Facts deleted")
    cascaded: List[FactRef] = Field(default_factory=list, description="Older facts deleted with them")
    candidates: List[Fact] = Field(default_factory=list, description="Closest current facts when nothing matched")


class ConversationPassage(BaseModel):
    """A sentence from a past conversation, labelled with who said it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    speaker: Literal["you", "agent", "summary"] = Field(..., description=(
        "'you' (the person), 'agent', or 'summary' (the conversation's summary)"))
    text: str = Field(..., description="What was said")


class ConversationMatch(BaseModel):
    """One exchange (or a conversation's summary) that answers the query."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation_id: str = Field(..., description="The conversation it was said in")
    title: Optional[str] = Field(None, description="The conversation's title")
    at: datetime = Field(..., description="When it was said (UTC)")
    date: _dt.date = Field(..., description="The day it was said (UTC)")
    passages: List[ConversationPassage] = Field(default_factory=list, description=(
        "What the person and the agent said, the best sentence each, or the summary's; the stored text of each "
        "side when one conversation was searched"))
    relevance: float = Field(..., ge=0.0, le=1.0, description=(
        "How well it matched the query, 0 to 1, for ordering only: compare it within one result, never "
        "across calls or against a fixed threshold"))


class DateRange(BaseModel):
    """A conversation search's time window: ``since`` / ``until``, or the query's date words (ranked first)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    phrase: Optional[str] = Field(None, description="The date words it came from ('last week'); None for since/until")
    start: Optional[datetime] = Field(None, description="Start of the window (UTC), None when open")
    end: Optional[datetime] = Field(None, description="End of the window (UTC), None when open")


class OlderSearch(BaseModel):
    """Whether a conversation search's detailed search over shelved conversations (no turn for 30 days) ran."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    available: bool = Field(..., description="The person has shelved conversations in the project")
    searched: bool = Field(..., description="The detailed search ran: asked for with include_older, or on its "
                                            "own because nothing else matched")
    refused: Optional[str] = Field(None, description=(
        "Why it did not run when it would have: person (one already running for the person), organization (four "
        "running) or hourly (thirty this hour); try again shortly"))


class ConversationSearchResult(BaseModel):
    """What ``motet.conversations.search`` found: matches best first, the window it applied, and whether the
    detailed search over shelved conversations ran."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    results: List[ConversationMatch] = Field(default_factory=list, description="Matches, best first; empty "
                                                                               "when nothing matched")
    date_range: Optional[DateRange] = Field(None, description="The window applied, or None")
    older: Optional[OlderSearch] = Field(None, description="The detailed search over shelved conversations")


class CommandError(BaseModel):
    """Structured error information for command failures."""

    type: str = Field(..., description="Error category (e.g. 'ToolExecutionError')")
    message: str = Field(..., description="User-facing error message")
    details: Dict[str, Any] = Field(default_factory=dict, description="Error context")
    recoverable: bool = Field(default=False, description="Whether the error is recoverable")
    retry_recommended: bool = Field(default=False, description="Whether retry is recommended")


class CommandMetadata(BaseModel):
    """Standard execution metadata for command responses."""

    command_id: str = Field(..., description="Unique command identifier")
    command_type: str = Field(..., description="Type of command executed")
    execution_time_ms: float = Field(..., description="Execution time in milliseconds")
    queue_time_ms: Optional[float] = Field(None, description="Time in queue before execution")
    worker_id: Optional[str] = Field(None, description="ID of worker that executed the command")
    retry_count: int = Field(default=0, description="Number of retry attempts")
    component: Optional[str] = Field(
        None,
        description="The component the command belongs to, which decided where it ran (core, core.media, platform, mcp, bundle:<id>, ...)",
    )
    resource_usage: Optional[Dict[str, Any]] = Field(None, description="Resource metrics")
    spend_usd: Optional[float] = Field(
        None,
        description=(
            "Estimated USD of the priced model calls made by the command and by the commands it "
            "waited for. Absent when none of them was priced: unknown, not free."
        ),
    )
    streaming_enabled: bool = Field(default=False, description="Whether streaming was used")
    stream_key: Optional[str] = Field(None, description="Redis stream key for streamed output")

    model_config = ConfigDict(extra="allow")


class CommandExecutionError(Exception):
    """Raised by ``motet.do()`` when a command fails.

    Catch this in bundle commands: in a bundle process, ``motet.do()``
    raises this class when the child command fails.
    """

    def __init__(
        self,
        error_type: str,
        message: str,
        details: Dict[str, Any],
        recoverable: bool,
        command_type: str,
        command_id: str,
    ):
        self.error_type = error_type
        self.message = message
        self.details = details
        self.recoverable = recoverable
        self.command_type = command_type
        self.command_id = command_id
        super().__init__(f"{command_type} failed: {message}")

    def __repr__(self) -> str:
        return (
            f"CommandExecutionError("
            f"error_type={self.error_type!r}, "
            f"message={self.message!r}, "
            f"command_type={self.command_type!r}, "
            f"command_id={self.command_id!r}, "
            f"recoverable={self.recoverable}"
            f")"
        )


class GatherExecutionError(CommandExecutionError):
    """Raised by ``motet.join()`` when parallel execution fails.

    ``partial_results`` matches a successful join: domain data per child,
    or ``{_error: True, ...}``.
    """

    def __init__(
        self,
        error_type: str,
        message: str,
        details: Dict[str, Any],
        recoverable: bool,
        command_type: str,
        command_id: str,
        partial_results: List[Any],
    ):
        super().__init__(
            error_type, message, details, recoverable, command_type, command_id
        )
        self.partial_results = partial_results

    def __repr__(self) -> str:
        return (
            f"GatherExecutionError("
            f"error_type={self.error_type!r}, "
            f"message={self.message!r}, "
            f"command_type={self.command_type!r}, "
            f"command_id={self.command_id!r}, "
            f"partial_results_count={len(self.partial_results)}"
            f")"
        )


class ApplyExecutionError(CommandExecutionError):
    """Raised by ``motet.apply()`` when every batch item fails."""

    def __init__(
        self,
        error_type: str,
        message: str,
        details: Dict[str, Any],
        recoverable: bool,
        command_type: str,
        command_id: str,
        total_inputs: int,
        successful: int,
        failed: int,
    ):
        super().__init__(
            error_type, message, details, recoverable, command_type, command_id
        )
        self.total_inputs = total_inputs
        self.successful = successful
        self.failed = failed

    def __repr__(self) -> str:
        return (
            f"ApplyExecutionError("
            f"error_type={self.error_type!r}, "
            f"message={self.message!r}, "
            f"command_type={self.command_type!r}, "
            f"total_inputs={self.total_inputs}, "
            f"successful={self.successful}, "
            f"failed={self.failed}"
            f")"
        )
