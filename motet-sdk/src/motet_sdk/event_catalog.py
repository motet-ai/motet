"""
Motet SDK - The platform's event catalog and EventBatch

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Typed models for the events a bundle's event handler can receive. The
    platform's documented ``core.*`` catalog (``CATALOG_VERSION``):

    ===============================  ===================
    Kind                             Model
    ===============================  ===================
    ``{command_type}_started``       ``CommandStarted``
    ``{command_type}_completed``     ``CommandCompleted``
    ``{command_type}_failed``        ``CommandFailed``
    ``core.conversation_created``    ``ConversationCreated``
    ``core.artifact_created``        ``ArtifactCreated``
    ``core.bundle_installed``        ``BundleInstalled``
    ``core.approval_requested``      ``ApprovalRequested``
    ``core.approval_decided``        ``ApprovalDecided``
    ``core.check_flagged``           ``CheckFlagged``
    ``core.schedule_stopped``        ``ScheduleStopped``
    ``webhook.{source}.{type}``      ``WebhookReceived``
    ===============================  ===================

    Every model is the event envelope (``event_id``, ``kind``, ``source``,
    ``timestamp``, ``provenance``) with a typed ``data``. A bundle's own
    events are ``BundleEvent``; subclass it with a typed ``data`` for a
    declared event. Lifecycle events carry ids, status and timing, never a
    command's result.

    ``EventBatch[T]`` is what a handler receives: an iterable of ``T``
    with the handler's id (``{bundle}:{handler}``), its name and the attempt.

    ``catalog_model`` names the model of an event the platform publishes,
    ``model_for_kind`` the model a handler of a kind (or a glob)
    receives, and ``is_triggerable`` says whether an event can wake a
    handler at all: a ``core`` catalog event published by the platform, a
    webhook delivery (``publisher: webhook``), or a bundle's event in its
    own namespace. Everything else on the bus
    (reasoning steps, turn states, MCP health) is live only.

    Pure: no I/O, no environment, no runtime.

Dependencies:
    - pydantic: the models and their validation
    - fnmatch: kind globs

Usage:
    from motet_sdk.events import EventBatch, CommandCompleted

    batch = EventBatch.validate(CommandCompleted, raw_events, handler_id="shop:review")
    for event in batch:
        event.data.command_id, event.data.tool_name, event.provenance.publisher

    model_for_kind("core.tool_execution_completed")   # CommandCompleted
    is_triggerable({"kind": "shop.order_placed", "provenance": {"publisher": "shop"}})  # True

Notes:
    - The catalog grows on demand; a new kind is a new version of
      ``CATALOG_VERSION``. Fields are added, never renamed or removed,
      within a version, and every model accepts extra fields.
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any, Dict, Generic, Iterable, Iterator, List, Mapping, Optional, Sequence, Type, TypeVar

from pydantic import BaseModel, ConfigDict, Field

CATALOG_VERSION = "1"
CORE_PUBLISHER = "core"
WEBHOOK_NAMESPACE = "webhook"
# Commands whose lifecycle is the delivery machinery's own: never triggerable.
INTERNAL_COMMAND_TYPES = frozenset({"core.event_handler_invoke"})


class EventProvenance(BaseModel):
    """Who published an event, as the runtime stamped it; a publisher cannot set it."""

    model_config = ConfigDict(extra="allow")

    publisher: str = Field(CORE_PUBLISHER, description="The bundle that published the event, or core for the platform")
    command_id: str = Field("", description="The command whose code published the event")
    principal_id: str = Field("", description="The principal that command ran as")
    tenant_id: str = Field("", description="The tenant the event belongs to")
    project_id: str = Field("", description="The project the event came from, where its handlers run; empty for a "
                                             "platform event, which runs in the default project")
    depth: int = Field(0, description="How many event handlers deep the publishing code ran (0 outside a handler)")


class MotetEvent(BaseModel):
    """An event as a handler receives it: the envelope and its ``data``."""

    model_config = ConfigDict(extra="allow")

    event_id: str = Field(..., description="The event's id: the same on every delivery and retry")
    kind: str = Field(..., description="The event kind, namespaced: core.*, {bundle}.*")
    source: str = Field("", description="What emitted the event (worker, a runtime component)")
    timestamp: Optional[str] = Field(None, description="When the event was published (ISO 8601, UTC)")
    provenance: EventProvenance = Field(default_factory=EventProvenance, description="Who published the event")
    data: Any = Field(default_factory=dict, description="The event's payload")


# --- command lifecycle ---


class CommandEventData(BaseModel):
    """What every command lifecycle event says: ids, status, where it ran. Never the result."""

    model_config = ConfigDict(extra="allow")

    command_id: str = Field(..., description="The command's id")
    command_type: str = Field(..., description="The command's type, e.g. core.tool_execution or shop.place_order")
    status: str = Field(..., description="started, success or error")
    worker_id: str = Field("", description="The worker that ran the command")
    task_id: Optional[str] = Field(None, description="The task the command belongs to")
    conversation_id: str = Field("", description="The conversation the command ran in, if any")
    tenant_id: str = Field("", description="The command's tenant")
    principal_id: str = Field("", description="The principal the command ran as")
    project_id: str = Field("", description="The command's project")
    tool_name: Optional[str] = Field(None, description="For a tool execution: the tool, e.g. mcp.github.list_prs")


class CommandStartedData(CommandEventData):
    """``{command_type}_started``."""

    started_at: Optional[str] = Field(None, description="When the command started (ISO 8601)")


class CommandCompletedData(CommandEventData):
    """``{command_type}_completed``. The result is read from the command's stored outcome, never the event."""

    execution_time_ms: Optional[int] = Field(None, description="How long the command ran, in milliseconds")
    started_at: Optional[str] = Field(None, description="When the command started (ISO 8601)")
    completed_at: Optional[str] = Field(None, description="When the command completed (ISO 8601)")


class CommandErrorInfo(BaseModel):
    """A failure's error type; its message stays with the command's outcome."""

    model_config = ConfigDict(extra="allow")

    type: str = Field("", description="The error's type name, e.g. TimeoutError")


class CommandFailedData(CommandEventData):
    """``{command_type}_failed``."""

    execution_time_ms: Optional[int] = Field(None, description="How long the command ran before it failed, in milliseconds")
    error: CommandErrorInfo = Field(default_factory=CommandErrorInfo, description="The error's type")


class CommandStarted(MotetEvent):
    """A command started: ``{command_type}_started``."""

    data: CommandStartedData


class CommandCompleted(MotetEvent):
    """A command completed: ``{command_type}_completed``."""

    data: CommandCompletedData


class CommandFailed(MotetEvent):
    """A command failed: ``{command_type}_failed``."""

    data: CommandFailedData


# --- conversations, artifacts, bundles ---


class ConversationCreatedData(BaseModel):
    """``core.conversation_created``: a conversation was registered for the first time."""

    model_config = ConfigDict(extra="allow")

    conversation_id: str = Field(..., description="The new conversation's id")
    tenant_id: str = Field("", description="Its tenant")
    principal_id: str = Field("", description="The principal it belongs to")
    project_id: str = Field("", description="Its project")
    agent_id: Optional[str] = Field(None, description="The agent it was created for")
    surface_id: Optional[str] = Field(None, description="The surface it was created on")
    parent_conversation_id: Optional[str] = Field(None, description="The conversation that spawned it, for a child")


class ConversationCreated(MotetEvent):
    """A conversation was created."""

    data: ConversationCreatedData


class ArtifactCreatedData(BaseModel):
    """``core.artifact_created``: an artifact was stored. Its content is read through the artifact store."""

    model_config = ConfigDict(extra="allow")

    artifact_id: str = Field(..., description="The artifact's id")
    kind: str = Field("unknown", description="The artifact's kind")
    content_type: str = Field("", description="Its MIME type")
    size_bytes: Optional[int] = Field(None, description="Its size in bytes, when known")
    source_artifact_id: Optional[str] = Field(None, description="The artifact it was derived from, if any")
    tenant_id: str = Field("", description="Its tenant")
    principal_id: str = Field("", description="The principal it belongs to")
    project_id: str = Field("", description="Its project")
    bundle_id: Optional[str] = Field(None, description="The bundle that stored it, if any")


class ArtifactCreated(MotetEvent):
    """An artifact was created."""

    data: ArtifactCreatedData


class BundleInstalledData(BaseModel):
    """``core.bundle_installed``: a bundle version was installed for the tenant (first install, upgrade or reinstall)."""

    model_config = ConfigDict(extra="allow")

    bundle_id: str = Field(..., description="The bundle's name")
    version: str = Field("", description="The version installed")
    publisher: str = Field("", description="The tenant that published it (motet for the platform)")
    change: str = Field("install", description="install, upgrade or reinstall")
    installed_by: str = Field("", description="Who installed it")
    tenant_id: str = Field("", description="The tenant it was installed for")


class BundleInstalled(MotetEvent):
    """A bundle was installed or upgraded."""

    data: BundleInstalledData


class ApprovalRequestedData(BaseModel):
    """``core.approval_requested``: a call needs approval under the tenant's tool policy and its turn or run waits.

    Ids and tool names only: the call's arguments are read through the approvals API by an approver.
    """

    model_config = ConfigDict(extra="allow")

    approval_id: str = Field(..., description="The request's id (GET /api/v1/approvals/{id})")
    tool_names: List[str] = Field(default_factory=list, description="The tools waiting for approval")
    principal_id: str = Field("", description="Whose turn or run waits")
    project_id: str = Field("", description="Its project")
    agent_id: str = Field("", description="Its agent, when an agent made the call")
    conversation_id: str = Field("", description="The conversation that waits, when there is one")
    expires_at: Optional[str] = Field(None, description="When it is refused unless decided (ISO 8601, UTC)")
    deciders: str = Field("approvers", description="Who decides: approvers, person_or_approvers, person (a command "
                                                   "on their own device) or person_then_approvers")
    tenant_id: str = Field("", description="The tenant")


class ApprovalRequested(MotetEvent):
    """A call is waiting for approval."""

    data: ApprovalRequestedData


class ApprovalDecidedData(BaseModel):
    """``core.approval_decided``: an approval request was approved, rejected or expired, and its turn or run resumed."""

    model_config = ConfigDict(extra="allow")

    approval_id: str = Field(..., description="The request's id")
    status: str = Field(..., description="approved, rejected or expired")
    tool_names: List[str] = Field(default_factory=list, description="The tools it was about")
    principal_id: str = Field("", description="Whose turn or run it was")
    project_id: str = Field("", description="Its project")
    conversation_id: str = Field("", description="The conversation, when there is one")
    decided_by: str = Field("", description="Who decided (system for an expiry)")
    edited: bool = Field(False, description="Whether the approver changed the arguments")
    resume_task_id: Optional[str] = Field(None, description="The task the turn or run resumed under")
    deciders: str = Field("approvers", description="Who decided it (as on the request)")
    tenant_id: str = Field("", description="The tenant")


class ApprovalDecided(MotetEvent):
    """An approval request was decided."""

    data: ApprovalDecidedData


class CheckFlaggedData(BaseModel):
    """``core.check_flagged``: one of the organization's machine checks hit (flagged, or blocked a call or result).

    Metadata only: the check, its verdict, the categories it found and where; never the content it read.
    """

    model_config = ConfigDict(extra="allow")

    outcome_id: str = Field(..., description="The outcome's id (GET /api/v1/checks/flags)")
    check_name: str = Field(..., description="secrets, personal_data or tool_injection")
    verdict: str = Field(..., description="flag, or block when the call was refused or the result withheld")
    categories: List[str] = Field(default_factory=list, description="What it found, e.g. aws_access_key, card_number")
    location: str = Field("", description="tool_arguments, tool_result or reply")
    tool_name: str = Field("", description="The tool, for a tool call or result")
    principal_id: str = Field("", description="Whose turn it was")
    project_id: str = Field("", description="Its project")
    agent_id: str = Field("", description="Its agent")
    conversation_id: str = Field("", description="The conversation")
    task_id: str = Field("", description="The turn's task")
    tenant_id: str = Field("", description="The tenant")


class CheckFlagged(MotetEvent):
    """A machine check hit."""

    data: CheckFlaggedData


class ScheduleStoppedData(BaseModel):
    """``core.schedule_stopped``: a schedule ended ``failed`` and does not run again until it is resumed.

    Ids and counts only: the error is read through the schedules API (``GET /api/v1/schedules/{id}``).
    """

    model_config = ConfigDict(extra="allow")

    schedule_id: str = Field(..., description="The schedule's id (GET /api/v1/schedules/{id})")
    status: str = Field("failed", description="The status it ended in")
    name: str = Field("", description="Its name, when it has one")
    command_type: str = Field("", description="What it runs, e.g. core.agent_turn")
    principal_id: str = Field("", description="Its owner, as whom its runs ran")
    project_id: str = Field("", description="Its project")
    failed_runs: int = Field(0, description="Failed runs in a row when it stopped")
    recurring: bool = Field(False, description="Whether it was a recurring schedule; a one-time one stops at its "
                                               "first failed run")
    tenant_id: str = Field("", description="The tenant")


class ScheduleStopped(MotetEvent):
    """A schedule stopped after failed runs."""

    data: ScheduleStoppedData


class WebhookReceivedData(BaseModel):
    """``webhook.{source}.{type}``: a request a tenant's webhook source received and verified."""

    model_config = ConfigDict(extra="allow")

    source: str = Field(..., description="The tenant's webhook source, e.g. github")
    type: str = Field(..., description="The event type as the sender named it, normalized, e.g. pull_request")
    delivery_id: str = Field("", description="The sender's delivery id; each is accepted once")
    received_at: Optional[str] = Field(None, description="When the platform received it (ISO 8601, UTC)")
    payload: Any = Field(None, description="The request body: parsed JSON, else the text")
    tenant_id: str = Field("", description="The tenant the source belongs to")


class WebhookReceived(MotetEvent):
    """A webhook delivery."""

    data: WebhookReceivedData


class BundleEvent(MotetEvent):
    """An event a bundle published in its own namespace. Subclass with a typed ``data`` for a declared event."""

    data: Any = Field(default_factory=dict, description="The event's payload as the bundle published it")


CORE_KINDS: Dict[str, Type[MotetEvent]] = {
    "core.conversation_created": ConversationCreated,
    "core.artifact_created": ArtifactCreated,
    "core.bundle_installed": BundleInstalled,
    "core.approval_requested": ApprovalRequested,
    "core.approval_decided": ApprovalDecided,
    "core.check_flagged": CheckFlagged,
    "core.schedule_stopped": ScheduleStopped,
}
LIFECYCLE_SUFFIXES: Dict[str, Type[MotetEvent]] = {
    "_started": CommandStarted,
    "_completed": CommandCompleted,
    "_failed": CommandFailed,
}


def _namespace(kind: str) -> str:
    head, sep, rest = str(kind or "").partition(".")
    return head if sep and rest else ""


def _lifecycle_model(kind: str) -> Optional[Type[MotetEvent]]:
    if _namespace(kind) == WEBHOOK_NAMESPACE:
        return None  # a sender's own type (Stripe's invoice.payment_failed) is not a command's lifecycle
    for suffix, model in LIFECYCLE_SUFFIXES.items():
        command_type = kind[: -len(suffix)] if kind.endswith(suffix) else ""
        if command_type and _namespace(command_type):
            return model
    return None


def catalog_model(kind: str, publisher: str = CORE_PUBLISHER) -> Optional[Type[MotetEvent]]:
    """The catalog model of an event the platform published; None when it is not in the catalog."""
    if str(publisher or CORE_PUBLISHER) != CORE_PUBLISHER:
        return None
    name = str(kind or "")
    return CORE_KINDS.get(name) or _lifecycle_model(name)


def is_triggerable(event: Mapping[str, Any]) -> bool:
    """True when ``event`` can wake a handler: a platform catalog event, or a bundle's event in its own namespace."""
    if not isinstance(event, Mapping):
        return False
    kind = str(event.get("kind") or "")
    provenance = event.get("provenance") if isinstance(event.get("provenance"), Mapping) else {}
    publisher = str(provenance.get("publisher") or CORE_PUBLISHER)
    if publisher == CORE_PUBLISHER:
        model = catalog_model(kind)
        if model is None:
            return False
        if model in LIFECYCLE_SUFFIXES.values():
            data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
            if str(data.get("command_type") or "") in INTERNAL_COMMAND_TYPES or any(
                    kind == f"{internal}{suffix}" for internal in INTERNAL_COMMAND_TYPES for suffix in LIFECYCLE_SUFFIXES):
                return False
        return True
    return _namespace(kind) == publisher


def model_for_kind(pattern: str) -> Type[MotetEvent]:
    """The model a handler of ``pattern`` (a kind or a glob) receives.

    A lifecycle kind (``*_started``, ``*_completed``, ``*_failed``: the
    suffixes are the platform's in every namespace) delivers its lifecycle
    model; a core catalog kind its own model; another kind in a bundle's
    namespace ``BundleEvent``; a glob over several core kinds
    ``MotetEvent``.
    """
    name = str(pattern or "").strip()
    namespace = _namespace(name)
    if namespace == WEBHOOK_NAMESPACE:
        return WebhookReceived
    for suffix, model in LIFECYCLE_SUFFIXES.items():
        if name.endswith(suffix):
            return model
    glob = any(ch in name for ch in "*?[")
    if namespace == "core":
        return MotetEvent if glob else (CORE_KINDS.get(name) or MotetEvent)
    if namespace and not any(ch in namespace for ch in "*?["):
        return BundleEvent
    return MotetEvent


def kind_matches(kind: str, patterns: Iterable[str]) -> bool:
    """True when ``kind`` matches one of the kind globs."""
    return any(fnmatchcase(str(kind or ""), str(p)) for p in patterns)


T = TypeVar("T", bound=MotetEvent)


class EventBatch(Generic[T]):
    """The events one handler invocation receives, in stream order."""

    def __init__(self, events: Sequence[T], *, handler_id: str = "", handler: str = "", attempt: int = 1) -> None:
        self._events: List[T] = list(events)
        self.handler_id = handler_id
        self.handler = handler
        self.attempt = int(attempt or 1)

    @classmethod
    def validate(
        cls, model: Type[T], raw: Iterable[Mapping[str, Any]], *, handler_id: str = "", handler: str = "",
        attempt: int = 1,
    ) -> "EventBatch[T]":
        """A batch of ``model`` from raw event mappings; raises ``pydantic.ValidationError`` on a bad event."""
        return cls([model.model_validate(dict(item)) for item in raw], handler_id=handler_id, handler=handler,
                   attempt=attempt)

    @property
    def events(self) -> List[T]:
        return list(self._events)

    @property
    def event_ids(self) -> List[str]:
        return [e.event_id for e in self._events]

    def __iter__(self) -> Iterator[T]:
        return iter(self._events)

    def __len__(self) -> int:
        return len(self._events)

    def __getitem__(self, index: int) -> T:
        return self._events[index]

    def __repr__(self) -> str:
        return f"EventBatch(handler_id={self.handler_id!r}, events={len(self._events)}, attempt={self.attempt})"


__all__ = [
    "ArtifactCreated",
    "ArtifactCreatedData",
    "BundleEvent",
    "ApprovalDecided",
    "ApprovalDecidedData",
    "ApprovalRequested",
    "CheckFlagged",
    "CheckFlaggedData",
    "ApprovalRequestedData",
    "BundleInstalled",
    "BundleInstalledData",
    "CATALOG_VERSION",
    "CORE_KINDS",
    "CORE_PUBLISHER",
    "CommandCompleted",
    "CommandCompletedData",
    "CommandErrorInfo",
    "CommandEventData",
    "CommandFailed",
    "CommandFailedData",
    "CommandStarted",
    "CommandStartedData",
    "ConversationCreated",
    "ConversationCreatedData",
    "EventBatch",
    "WEBHOOK_NAMESPACE",
    "WebhookReceived",
    "WebhookReceivedData",
    "EventProvenance",
    "LIFECYCLE_SUFFIXES",
    "MotetEvent",
    "catalog_model",
    "is_triggerable",
    "kind_matches",
    "model_for_kind",
]
