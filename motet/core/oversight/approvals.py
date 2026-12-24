"""
Motet - Approvals: a call that needs approval waits for an approver

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    When a turn's agent calls a tool its organization's policy says needs
    approval (``tool_policy.Effect.APPROVE``), the loop suspends the turn
    on a checkpoint of kind ``approval`` and the seat appends a request
    (``request_approval``) to ``{tenant}:approvals:requests``: in clear who,
    where and which tools; sealed, the calls' arguments. The platform
    ingests it into ``catalog.approvals`` (``row_from_request_event``,
    ``write_requests``).

    Who decides is the request's ``deciders`` (``can_decide``):

    - ``approvers``: the holders of an open ``approver`` grant whose scope
      takes in the turn's project and agent (``approver_ids``); until there
      are any, the organization's own tenant admins. An approver may decide
      a call from their own turn.
    - ``person_or_approvers``: a workflow step its author asked to confirm;
      the person running it or an approver.
    - ``person``: a command on the person's own device
      (``motet.core.devices.shell_policy``), or a call of a tool that asks
      the person (``call_gate.asks_person``: ``core.schedule_command``);
      only they decide. Approving a command, they may also save "always
      allow" for its pattern on that device (``remember``).
    - ``person_then_approvers``: such a command or call that an
      organization ``approve`` rule matches; the person first, then the
      approvers. The person's approval
      is recorded (``person_decided_by``) and the request waits on for an
      approver other than the person.

    The person decides a command as the agent wrote it; only approvers
    edit arguments. ``core.approval_requested``
    and ``core.approval_decided`` go out on the tenant's event stream
    (``announce``: ids and tool names), so a handler can tell approvers.

    A final decision (``decide``) writes its Audit row first, then the row
    (pending only, so two approvers never both decide), then what was
    approved to ``{tenant}:approvals:decided:{task}`` (read-only for seats),
    keyed by the task the turn resumes under, and then resumes the turn as
    its person with ``core.resume_agent_turn``: approved calls run with the
    arguments the approver let through; rejected ones get a refusal the
    agent reads. ``expire_due`` expires pending requests past their end
    (24 hours) as a refusal; a tenant whose Valkey sleeps is left for the
    first pass after its wake (``awake_only``, counted as
    ``waiting_asleep``), and ``decide`` refuses an approval past a
    request's end whether or not the pass has reached it. ``core.tool_execution`` runs a tool needing
    approval only when ``approved_for_task`` finds it, with those very
    arguments, approved for its task. Both sides hash the arguments as the
    tool reads them (``approval_arguments_hash``: its call policy, or its
    Pydantic schema with defaults filled in), so a call approved as the
    model wrote it still matches when ``core.tool_call`` runs it validated.

    A request the person decides that no client of theirs has shown
    (``mark_seen``: a chat or task stream delivered its ``suspended``
    frame, or they read it through the API) is announced on their device
    after ``NOTIFY_AFTER_SECONDS`` (``notify_unseen``, a platform job): a
    desktop notice through ``core.device_notify``, once per request. Both
    marks are columns on the request's row (``seen_at``, ``notified_at``),
    so the pass reads no tenant's Valkey; a request in a sleeping tenant
    is told after the tenant's wake (``waiting_asleep``).

Dependencies:
    - motet.core.privacy.sealed_record: the public and sealed type
    - motet.core.privacy.grants: the approver grant
    - motet.core.records.catalog: the catalog pool
    - motet.core.audit.events: the Audit rows

Usage:
    from motet.core.oversight.approvals import decide, Decision

    decide("acme", approval_id, Decision.APPROVE, actor="lead-1", edits={"call_1": {"title": "Fixed"}})
    decide("acme", approval_id, Decision.APPROVE, actor="alice", remember=True)   # the person: always allow

Notes:
    - The checkpoint the request names outlives the request
      (``APPROVAL_CHECKPOINT_TTL_SECONDS``), so expiry still finds it to resume.
    - An approval is good for the task it resumed: the same tool with the
      same arguments again in that task runs; anything else asks again.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import structlog

from motet.core.distributed.tenant_keys import tenant_key
from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

#: How long a request waits for a decision before it expires as a refusal.
APPROVAL_HOURS = 24
#: How long the record of what was approved for a resumed task is kept.
DECIDED_TTL_SECONDS = 2 * 24 * 3600
#: How long a request the person decides waits unseen before their device is told.
NOTIFY_AFTER_SECONDS = 30
#: How many unmarked requests one notice pass reads (a sleeping tenant's stay unmarked until its wake).
NOTIFY_BATCH = 1000
NOTIFY_TITLE = "Motet: a command waits for your approval"
NOTIFY_BODY = "An agent wants to run a command on this device ({tools}). Open the conversation to run or refuse it."
NOTE_MAX_CHARS = 500
STREAM_LOGICAL = "approvals:requests"
STREAM_MAXLEN = 10_000
KIND_REQUEST = "request"

AUDIT_REQUESTED = "approval.requested"
AUDIT_APPROVED = "approval.approved"
AUDIT_REJECTED = "approval.rejected"
AUDIT_EXPIRED = "approval.expired"
AUDIT_PERSON_APPROVED = "approval.person_approved"
VIEW_ACTION = "api.approval_view"

#: What the person is told when a call goes to approval.
NOTICE = "This action needs approval. Approvers in your organization will see its details."
NOTICE_PERSON = "This command on your device waits for your approval: run it once, always allow it there, or refuse it."
NOTICE_PERSON_THEN_APPROVERS = ("This command on your device waits for your approval, then for your organization's "
                                "approvers.")
#: The same, for a call of a tool that asks the person (not a command on their device).
NOTICE_PERSON_CALL = "This waits for your approval before the agent goes on: approve it or refuse it."
NOTICE_PERSON_CALL_THEN_APPROVERS = ("This waits for your approval before the agent goes on, then for your "
                                     "organization's approvers.")
REFUSED_BY_APPROVER = "An approver in your organization did not approve this call, so it did not run."
REFUSED_BY_PERSON = "The person did not approve this call, so it did not run."
REFUSED_EXPIRED = "Nobody approved this call within 24 hours, so it did not run."
NEEDS_APPROVAL = ("Your organization's tool policy says {tool} needs approval before it runs, and this conversation "
                  "cannot wait for an approval (it comes through a client that runs its own tools, or a workflow a "
                  "sub-agent started). It did not run. Tell the person it needs approval: an admin can allow the "
                  "tool for them, or they can ask for it in a chat that waits for approvals.")
NEEDS_PERSON = ("{tool} asks the person before it runs, and this call cannot wait for them (it comes from a scheduled "
                "run, the OpenAI-compatible API, a client that runs its own tools, or a workflow a sub-agent started). "
                "It did not run. Tell the person: they can ask for it in a chat, where it waits for their approval, "
                "or an admin can allow the tool for them in tool policy.")
DENIED = "Your organization's tool policy does not allow {tool}. It did not run."


class Status(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class Waits(str, Enum):
    """What a request holds up, which decides how a decision resumes it."""

    TURN = "turn"
    SUBAGENT = "subagent"
    WORKFLOW = "workflow"


class Deciders(str, Enum):
    """Who decides a request."""

    APPROVERS = "approvers"
    PERSON_OR_APPROVERS = "person_or_approvers"
    PERSON = "person"
    PERSON_THEN_APPROVERS = "person_then_approvers"

    @classmethod
    def needed(cls, *, person: bool, approvers: bool) -> "Deciders":
        """Who decides calls that need the person, the approvers, or both (the person first)."""
        if person:
            return cls.PERSON_THEN_APPROVERS if approvers else cls.PERSON
        return cls.APPROVERS


def notice_for(deciders: "Deciders", *, device_command: bool = True) -> str:
    """What the person is told while a request of theirs waits (``device_command``: one of its calls is a command on
    their device, else a tool that asks them)."""
    if device_command:
        notices = {Deciders.PERSON: NOTICE_PERSON, Deciders.PERSON_THEN_APPROVERS: NOTICE_PERSON_THEN_APPROVERS}
    else:
        notices = {Deciders.PERSON: NOTICE_PERSON_CALL, Deciders.PERSON_THEN_APPROVERS: NOTICE_PERSON_CALL_THEN_APPROVERS}
    return notices.get(deciders, NOTICE)


class Decision(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"
    EXPIRE = "expire"


_DECIDED_STATUS = {Decision.APPROVE: Status.APPROVED, Decision.REJECT: Status.REJECTED, Decision.EXPIRE: Status.EXPIRED}
_DECIDED_AUDIT = {Decision.APPROVE: AUDIT_APPROVED, Decision.REJECT: AUDIT_REJECTED, Decision.EXPIRE: AUDIT_EXPIRED}


class ApprovalErrorCode(str, Enum):
    NOT_FOUND = "not_found"
    NOT_PENDING = "not_pending"
    NOT_APPROVER = "not_approver"
    INVALID = "invalid"


class ApprovalError(Exception):
    """A decision the request does not allow."""

    def __init__(self, code: ApprovalErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Approval:
    """One request: a suspended turn's calls waiting for a decision. ``sealed`` holds the calls' arguments."""

    approval_id: str
    tenant_id: str
    principal_id: str
    checkpoint_id: str
    created_at: datetime
    expires_at: datetime
    project_id: str = ""
    agent_id: str = ""
    conversation_id: str = ""
    task_id: str = ""
    tool_names: Tuple[str, ...] = ()
    status: Status = Status.PENDING
    sealed: Optional[Dict[str, Any]] = None
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_note: str = ""
    edited: bool = False
    decision_sealed: Optional[Dict[str, Any]] = None
    resume_task_id: Optional[str] = None
    #: What the request holds up: a chat turn, a sub-agent (its parent turn waits on it) or a workflow run's step.
    waits: str = "turn"
    #: The conversation the person sees (a sub-agent's request lives in its own conversation).
    root_conversation_id: str = ""
    workflow_run_id: str = ""
    #: Who decides (``Deciders``).
    deciders: str = Deciders.APPROVERS.value
    #: The person's approval of a request the approvers decide next.
    person_decided_by: Optional[str] = None
    person_decided_at: Optional[datetime] = None

    @property
    def pending(self) -> bool:
        return self.status is Status.PENDING

    @property
    def awaits_person(self) -> bool:
        """Only the person decides it now."""
        return self.deciders == Deciders.PERSON.value or (
            self.deciders == Deciders.PERSON_THEN_APPROVERS.value and self.person_decided_at is None)


def content_key(tenant_id: str, approval_id: str) -> str:
    """The key a request's sealed calls are bound to."""
    return tenant_key(tenant_id, f"approval:{approval_id}")


def decision_key(tenant_id: str, approval_id: str) -> str:
    """The key an approver's edited arguments are bound to."""
    return tenant_key(tenant_id, f"approval:{approval_id}:decision")


def stream_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, STREAM_LOGICAL)


def decided_key(tenant_id: str, task_id: str) -> str:
    """``{tenant}:approvals:decided:{task}``: what was approved for a resumed task (read-only for seats)."""
    return tenant_key(tenant_id, f"approvals:decided:{task_id}")


def arguments_hash(parameters: Mapping[str, Any]) -> str:
    """A stable hash of a call's arguments: the approved ones must be the ones that run."""
    return hashlib.sha256(json.dumps(parameters or {}, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def approval_arguments_hash(tool_name: str, parameters: Mapping[str, Any]) -> str:
    """The hash an approval binds a call with: its arguments as the tool reads them, so where it runs they match
    the ones the person approved. A tool with a call policy reads them through it (a command's defaults filled
    in); any other tool through its Pydantic schema (``call_checks.schema_arguments``), the form
    ``core.tool_call`` hands its target, so a call approved as the model wrote it matches the call that runs.
    Arguments that do not fit the schema are hashed as given: such a call is refused before it runs."""
    from pydantic import ValidationError

    import motet.core.tools  # noqa: F401  (registers the built-ins on the shared registry)
    from motet.core.oversight.call_policy import call_policy
    from motet.core.tools.call_checks import schema_arguments
    from motet.core.tools.registry import registry

    policy = call_policy(tool_name)
    if policy is not None:
        return arguments_hash(policy.arguments(parameters))
    try:
        read = schema_arguments(registry, tool_name, dict(parameters or {}))
    except ValidationError:
        read = dict(parameters or {})
    return arguments_hash(read)


def call_target(call: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """The tool a call runs and its arguments: a ``core.tool_call`` names its target."""
    name = str(call.get("tool_name") or "").strip()
    raw = call.get("parameters")
    params: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    if name == "core.tool_call":
        target = str(params.get("tool_name") or "").strip()
        inner = params.get("parameters")
        return target, dict(inner) if isinstance(inner, dict) else {}
    return name, params


def with_target_parameters(call: Mapping[str, Any], parameters: Dict[str, Any]) -> Dict[str, Any]:
    """The call with its target's arguments replaced (inside ``core.tool_call`` when it dispatches)."""
    out = dict(call)
    if str(call.get("tool_name") or "").strip() == "core.tool_call":
        outer = dict(call.get("parameters") or {})
        outer["parameters"] = dict(parameters)
        out["parameters"] = outer
    else:
        out["parameters"] = dict(parameters)
    return out


# ---------------------------------------------------------------------------
# The request (the seat)
# ---------------------------------------------------------------------------


def request_approval(motet: Any, *, checkpoint_id: str, calls: Sequence[Mapping[str, Any]], gated_ids: Set[str],
                     agent_id: Optional[str], waits: Waits = Waits.TURN, root_conversation_id: str = "",
                     workflow_run_id: str = "", deciders: Deciders = Deciders.APPROVERS,
                     notes: Optional[Mapping[str, Mapping[str, Any]]] = None) -> Approval:
    """Append the request for a suspended turn and its ``approval.requested`` Audit row; the request.

    ``notes`` (by call id) is what a gated call keeps with its arguments,
    sealed with them: a command on the person's device (``ShellDecision.note``)
    or the conversation an ask names (``ask``). A gated call with neither keeps
    its tool's words for it (``call_summary``).

    Raises when either cannot be appended: a turn must never wait on a
    request nobody can see.
    """
    from motet.core.audit.events import record_api_action
    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.oversight.call_summary import summarize_call
    from motet.core.privacy.sealed_record import SealedRecord

    tenant_id = str(getattr(motet, "tenant_id", "") or "")
    principal_id = str(getattr(motet, "principal_id", "") or "")
    project_id = str(getattr(motet, "project_id", "") or "default")
    now = datetime.now(timezone.utc)
    entries: List[Dict[str, Any]] = []
    for call in calls:
        target, params = call_target(call)
        call_id = str(call.get("tool_call_id") or "")
        entry: Dict[str, Any] = {"tool_call_id": call_id, "tool_name": target, "parameters": params,
                                 "gated": call_id in gated_ids}
        if notes and call_id in notes:
            note = dict(notes[call_id])
            if "ask" in note:
                entry["ask"] = dict(note["ask"])  # the conversation it asks, as Motet's record titles it
            else:
                entry["shell"] = note
        elif entry["gated"]:
            summary = summarize_call(target, params)
            if summary:
                entry["summary"] = summary
        entries.append(entry)
    tool_names = sorted({str(e["tool_name"]) for e in entries if e["gated"]})
    approval = Approval(
        approval_id=str(uuid.uuid4()), tenant_id=tenant_id, principal_id=principal_id, checkpoint_id=checkpoint_id,
        created_at=now, expires_at=now + timedelta(hours=APPROVAL_HOURS), project_id=project_id,
        agent_id=str(agent_id or ""), conversation_id=str(getattr(motet, "conversation_id", "") or ""),
        task_id=str(getattr(motet, "task_id", "") or ""), tool_names=tuple(tool_names), waits=Waits(waits).value,
        root_conversation_id=root_conversation_id or str(getattr(motet, "conversation_id", "") or ""),
        workflow_run_id=workflow_run_id, deciders=Deciders(deciders).value)
    stored = SealedRecord(public={}, content={"calls": entries}).seal(
        key=content_key(tenant_id, approval.approval_id), tenant_id=tenant_id, project_id=project_id,
        principal_id=principal_id)
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": AUDIT_REQUESTED, "task_id": approval.task_id,
        "conversation_id": approval.conversation_id, "tenant_id": tenant_id, "principal_id": principal_id,
        "project_id": project_id, "metadata": {"agent_id": approval.agent_id},
        "created_at": now.replace(tzinfo=None).isoformat(), "subject_id": principal_id,
        "grant_id": approval.approval_id, "detail": f"needs approval: {', '.join(tool_names)}",
    }, strict=True)
    get_portal_redis_client("approvals").xadd(stream_key(tenant_id), {
        "kind": KIND_REQUEST, "approval_id": approval.approval_id, "tenant_id": tenant_id,
        "principal_id": principal_id, "project_id": project_id, "agent_id": approval.agent_id,
        "conversation_id": approval.conversation_id, "task_id": approval.task_id, "checkpoint_id": checkpoint_id,
        "tool_names": json.dumps(tool_names), "created_at": now.isoformat(),
        "expires_at": approval.expires_at.isoformat(), "sealed": json.dumps(stored["sealed"], separators=(",", ":")),
        "waits": approval.waits, "root_conversation_id": approval.root_conversation_id,
        "workflow_run_id": approval.workflow_run_id, "deciders": approval.deciders,
    }, maxlen=STREAM_MAXLEN, approximate=True)
    logger.info("approval_requested", tenant_id=tenant_id, approval_id=approval.approval_id, tools=tool_names,
                checkpoint_id=checkpoint_id, deciders=approval.deciders)
    announce(approval, requested=True)
    return approval


def approval_frame(approval: Approval, notes: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """The ``approval`` a suspended turn's frame carries to the person's client (Chat Explorer or an app).

    Enough to show the card and decide from it: who decides, whether the
    person does now, the gated commands' device and reason (their text is
    in the frame's ``handed_back_tool_calls``) and what "always allow"
    would save, and the routes that decide.
    """
    commands = [{"tool_call_id": call_id, **{k: note.get(k) for k in
                 ("device_id", "escalate", "reason", "asks", "suggested_patterns")}} for call_id, note in notes.items()]
    choices = ["approve", "reject"]
    if approval.awaits_person and any(c.get("suggested_patterns") for c in commands):
        choices.insert(1, "always_allow")
    base = f"/api/v1/approvals/{approval.approval_id}"
    return {"approval_id": approval.approval_id, "tool_names": list(approval.tool_names),
            "expires_at": approval.expires_at.isoformat(),
            "notice": notice_for(Deciders(approval.deciders), device_command=bool(commands)),
            "deciders": approval.deciders,
            "you_decide": approval.awaits_person or approval.deciders == Deciders.PERSON_OR_APPROVERS.value,
            "choices": choices, "commands": commands,
            "decide": {"approve": f"{base}/approve", "reject": f"{base}/reject"}}


def announce(approval: Approval, *, requested: bool) -> None:
    """``core.approval_requested`` or ``core.approval_decided`` on the tenant's event stream (ids, never arguments).

    A handler can tell approvers (a chat channel, mail); an app can refresh. Never raises.
    """
    from motet.core.workers.core_events import APPROVAL_DECIDED, APPROVAL_REQUESTED, publish_core_event

    data: Dict[str, Any] = {
        "approval_id": approval.approval_id, "tool_names": list(approval.tool_names),
        "principal_id": approval.principal_id, "project_id": approval.project_id,
        "conversation_id": approval.conversation_id, "deciders": approval.deciders,
    }
    if requested:
        data.update({"agent_id": approval.agent_id, "expires_at": approval.expires_at.isoformat()})
    else:
        data.update({"status": approval.status.value, "decided_by": approval.decided_by or "",
                     "edited": approval.edited, "resume_task_id": approval.resume_task_id})
    publish_core_event(APPROVAL_REQUESTED if requested else APPROVAL_DECIDED, data, tenant_id=approval.tenant_id,
                       source="approvals", project_id=approval.project_id or "")


# ---------------------------------------------------------------------------
# The ingest (the platform)
# ---------------------------------------------------------------------------


def row_from_request_event(_entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """A request as the ingest writes it; None for anything else (dropped, logged by the ingest)."""
    if fields.get("kind") != KIND_REQUEST or not fields.get("approval_id") or not fields.get("checkpoint_id"):
        return None
    try:
        return {
            "approval_id": fields["approval_id"], "tenant_id": fields.get("tenant_id") or "",
            "principal_id": fields.get("principal_id") or "", "project_id": fields.get("project_id") or "",
            "agent_id": fields.get("agent_id") or "", "conversation_id": fields.get("conversation_id") or "",
            "task_id": fields.get("task_id") or "", "checkpoint_id": fields["checkpoint_id"],
            "tool_names": tuple(json.loads(fields.get("tool_names") or "[]")),
            "created_at": datetime.fromisoformat(fields["created_at"]),
            "expires_at": datetime.fromisoformat(fields["expires_at"]),
            "sealed": json.loads(fields["sealed"]) if fields.get("sealed") else None,
            "waits": fields.get("waits") if fields.get("waits") in {w.value for w in Waits} else Waits.TURN.value,
            "root_conversation_id": fields.get("root_conversation_id") or fields.get("conversation_id") or "",
            "workflow_run_id": fields.get("workflow_run_id") or "",
            "deciders": fields.get("deciders") if fields.get("deciders") in {d.value for d in Deciders}
            else Deciders.APPROVERS.value,
        }
    except (KeyError, ValueError) as exc:
        logger.warning("approval_request_unreadable", approval_id=fields.get("approval_id"), error=str(exc))
        return None


def write_requests(_conn: Any, rows: List[Dict[str, Any]]) -> int:
    """Insert the requests into ``catalog.approvals`` (a re-read entry is a no-op); how many."""
    record = get_approval_record()
    for row in rows:
        record.insert(Approval(**row))
    return len(rows)


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------

_COLUMNS = ("approval_id", "tenant_id", "principal_id", "checkpoint_id", "created_at", "expires_at", "project_id",
            "agent_id", "conversation_id", "task_id", "tool_names", "status", "sealed", "decided_by", "decided_at",
            "decision_note", "edited", "decision_sealed", "resume_task_id", "waits", "root_conversation_id",
            "workflow_run_id", "deciders", "person_decided_by", "person_decided_at")


def _approval(values: Sequence[Any]) -> Approval:
    row = dict(zip(_COLUMNS, values))
    for name in ("sealed", "decision_sealed"):
        if isinstance(row[name], str):
            row[name] = json.loads(row[name])
    row["tool_names"] = tuple(row["tool_names"] or ())
    row["status"] = Status(row["status"])
    row["decision_note"] = row["decision_note"] or ""
    return Approval(**row)


@dataclass(frozen=True)
class Metrics:
    """Decided requests in a window: how many of each, and how long a decision took."""

    approved: int = 0
    rejected: int = 0
    expired: int = 0
    pending: int = 0
    median_seconds: Optional[float] = None
    p90_seconds: Optional[float] = None


class ApprovalRecord:
    """What the approvals API, the ingest and expiry need from ``catalog.approvals``."""

    def insert(self, approval: Approval) -> bool: raise NotImplementedError
    def get(self, tenant_id: str, approval_id: str) -> Optional[Approval]: raise NotImplementedError
    def list(self, tenant_id: str, *, status: Optional[Status] = None, principal_id: Optional[str] = None,
             conversation_id: Optional[str] = None, limit: int = 200) -> List[Approval]: raise NotImplementedError
    def decide(self, tenant_id: str, approval_id: str, *, status: Status, decided_by: str, note: str, edited: bool,
               decision_sealed: Optional[Dict[str, Any]]) -> bool:
        """Record a decision on a pending request; False when it is no longer pending."""
        raise NotImplementedError
    def person_approve(self, tenant_id: str, approval_id: str, *, person: str) -> bool:
        """Record the person's approval of a pending request the approvers decide next; False when it is not."""
        raise NotImplementedError
    def set_resume_task(self, tenant_id: str, approval_id: str, task_id: str) -> None: raise NotImplementedError
    def due(self, now: datetime, *, limit: int = 100) -> List[Approval]:
        """Pending requests past their end, any tenant."""
        raise NotImplementedError
    def awaiting_person(self, created_before: datetime, *, limit: int = 100) -> List[Approval]:
        """Pending requests only their person decides now, made before ``created_before``, still open, neither
        seen nor notified, any tenant."""
        raise NotImplementedError
    def mark_seen(self, tenant_id: str, approval_ids: Sequence[str]) -> None:
        """A client of the person's showed these requests (``seen_at``; the first mark stays)."""
        raise NotImplementedError
    def mark_notified(self, tenant_id: str, approval_id: str) -> None:
        """The person's device was told of the request, or there was none to tell (``notified_at``)."""
        raise NotImplementedError
    def metrics(self, tenant_id: str, *, since: datetime) -> Metrics: raise NotImplementedError

    def count_pending(self, tenant_id: str) -> int: raise NotImplementedError


class PostgresApprovalRecord(ApprovalRecord):
    """``catalog.approvals`` through the catalog login."""

    def __init__(self, pool: Any = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> Any:
        from motet.core.records.catalog import catalog_pool

        return self._pool or catalog_pool()

    def insert(self, approval: Approval) -> bool:
        from motet.core.records.postgres import jsonb

        def _fn(cur: Any) -> bool:
            cur.execute(
                "INSERT INTO catalog.approvals (approval_id, tenant_id, principal_id, checkpoint_id, created_at, "
                "expires_at, project_id, agent_id, conversation_id, task_id, tool_names, sealed, waits, "
                "root_conversation_id, workflow_run_id, deciders) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (approval_id) DO NOTHING",
                (approval.approval_id, approval.tenant_id, approval.principal_id, approval.checkpoint_id,
                 approval.created_at, approval.expires_at, approval.project_id, approval.agent_id,
                 approval.conversation_id, approval.task_id, list(approval.tool_names),
                 jsonb(approval.sealed) if approval.sealed is not None else None, approval.waits,
                 approval.root_conversation_id, approval.workflow_run_id, approval.deciders))
            return bool(cur.rowcount == 1)

        return bool(self.pool.run("approvals_insert", _fn))

    def get(self, tenant_id: str, approval_id: str) -> Optional[Approval]:
        def _fn(cur: Any) -> Optional[Approval]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.approvals WHERE tenant_id = %s AND approval_id = %s",
                        (tenant_id, approval_id))
            found = cur.fetchone()
            return _approval(found) if found else None

        result: Optional[Approval] = self.pool.run("approvals_get", _fn)
        return result

    def list(self, tenant_id: str, *, status: Optional[Status] = None, principal_id: Optional[str] = None,
             conversation_id: Optional[str] = None, limit: int = 200) -> List[Approval]:
        clauses, params = ["tenant_id = %s"], [tenant_id]
        for column, value in (("status", status.value if status else None), ("principal_id", principal_id)):
            if value:
                clauses.append(f"{column} = %s")
                params.append(value)
        if conversation_id:
            # A sub-agent's request belongs to the conversation the person sees too.
            clauses.append("(conversation_id = %s OR root_conversation_id = %s)")
            params.extend([conversation_id, conversation_id])

        def _fn(cur: Any) -> List[Approval]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.approvals WHERE {' AND '.join(clauses)} "
                        "ORDER BY (status = 'pending') DESC, created_at DESC LIMIT %s", (*params, limit))
            return [_approval(values) for values in cur.fetchall()]

        result: List[Approval] = self.pool.run("approvals_list", _fn)
        return result

    def decide(self, tenant_id: str, approval_id: str, *, status: Status, decided_by: str, note: str, edited: bool,
               decision_sealed: Optional[Dict[str, Any]]) -> bool:
        from motet.core.records.postgres import jsonb

        def _fn(cur: Any) -> bool:
            cur.execute(
                "UPDATE catalog.approvals SET status = %s, decided_by = %s, decided_at = now(), decision_note = %s, "
                "edited = %s, decision_sealed = %s WHERE tenant_id = %s AND approval_id = %s AND status = 'pending'",
                (status.value, decided_by, note, edited, jsonb(decision_sealed) if decision_sealed else None,
                 tenant_id, approval_id))
            return bool(cur.rowcount == 1)

        return bool(self.pool.run("approvals_decide", _fn))

    def person_approve(self, tenant_id: str, approval_id: str, *, person: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute(
                "UPDATE catalog.approvals SET person_decided_by = %s, person_decided_at = now() "
                "WHERE tenant_id = %s AND approval_id = %s AND status = 'pending' AND person_decided_at IS NULL",
                (person, tenant_id, approval_id))
            return bool(cur.rowcount == 1)

        return bool(self.pool.run("approvals_person_approve", _fn))

    def set_resume_task(self, tenant_id: str, approval_id: str, task_id: str) -> None:
        def _fn(cur: Any) -> None:
            cur.execute("UPDATE catalog.approvals SET resume_task_id = %s WHERE tenant_id = %s AND approval_id = %s",
                        (task_id, tenant_id, approval_id))

        self.pool.run("approvals_resume_task", _fn)

    def due(self, now: datetime, *, limit: int = 100) -> List[Approval]:
        def _fn(cur: Any) -> List[Approval]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.approvals WHERE status = 'pending' "
                        "AND expires_at <= %s ORDER BY expires_at LIMIT %s", (now, limit))
            return [_approval(values) for values in cur.fetchall()]

        result: List[Approval] = self.pool.run("approvals_due", _fn)
        return result

    def awaiting_person(self, created_before: datetime, *, limit: int = 100) -> List[Approval]:
        def _fn(cur: Any) -> List[Approval]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.approvals WHERE status = 'pending' "
                        "AND seen_at IS NULL AND notified_at IS NULL "
                        "AND person_decided_at IS NULL AND deciders IN ('person', 'person_then_approvers') "
                        "AND created_at <= %s AND expires_at > now() ORDER BY created_at LIMIT %s",
                        (created_before, limit))
            return [_approval(values) for values in cur.fetchall()]

        result: List[Approval] = self.pool.run("approvals_awaiting_person", _fn)
        return result

    def mark_seen(self, tenant_id: str, approval_ids: Sequence[str]) -> None:
        def _fn(cur: Any) -> None:
            cur.execute("UPDATE catalog.approvals SET seen_at = now() WHERE tenant_id = %s "
                        "AND approval_id = ANY(%s) AND seen_at IS NULL", (tenant_id, list(approval_ids)))

        self.pool.run("approvals_mark_seen", _fn)

    def mark_notified(self, tenant_id: str, approval_id: str) -> None:
        def _fn(cur: Any) -> None:
            cur.execute("UPDATE catalog.approvals SET notified_at = now() WHERE tenant_id = %s "
                        "AND approval_id = %s AND notified_at IS NULL", (tenant_id, approval_id))

        self.pool.run("approvals_mark_notified", _fn)

    def metrics(self, tenant_id: str, *, since: datetime) -> Metrics:
        def _fn(cur: Any) -> Metrics:
            cur.execute(
                "SELECT count(*) FILTER (WHERE status = 'approved'), count(*) FILTER (WHERE status = 'rejected'), "
                "count(*) FILTER (WHERE status = 'expired'), count(*) FILTER (WHERE status = 'pending'), "
                "percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM decided_at - created_at)) "
                "FILTER (WHERE status IN ('approved', 'rejected')), "
                "percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM decided_at - created_at)) "
                "FILTER (WHERE status IN ('approved', 'rejected')) "
                "FROM catalog.approvals WHERE tenant_id = %s AND created_at >= %s", (tenant_id, since))
            a, r, e, p, median, p90 = cur.fetchone()
            return Metrics(approved=int(a or 0), rejected=int(r or 0), expired=int(e or 0), pending=int(p or 0),
                           median_seconds=float(median) if median is not None else None,
                           p90_seconds=float(p90) if p90 is not None else None)

        result: Metrics = self.pool.run("approvals_metrics", _fn)
        return result

    def count_pending(self, tenant_id: str) -> int:
        """Requests waiting for a decision and not yet expired."""
        def _fn(cur: Any) -> int:
            cur.execute("SELECT count(*) FROM catalog.approvals WHERE tenant_id = %s AND status = 'pending' "
                        "AND expires_at > now()", (tenant_id,))
            return int(cur.fetchone()[0])

        result: int = self.pool.run("approvals_count_pending", _fn)
        return result


record_slot: RecordSlot[ApprovalRecord] = RecordSlot(PostgresApprovalRecord)
get_approval_record = record_slot.get


# ---------------------------------------------------------------------------
# Who decides
# ---------------------------------------------------------------------------


def _approver_grants(tenant_id: str, project_id: str, agent_id: str) -> List[Any]:
    from motet.core.privacy.grants import GrantKind, get_grant_record

    now = datetime.now(timezone.utc)
    return [g for g in get_grant_record().list_kind(tenant_id, GrantKind.APPROVER, ended_since=now)
            if g.active(now) and (g.project_id is None or g.project_id == project_id)
            and (g.agent_id is None or g.agent_id == agent_id)]


def approver_ids(approval: Approval) -> Optional[Set[str]]:
    """Who approves the request: the approvers whose scope takes it in; None means the organization's admins."""
    holders = {g.holder_id for g in _approver_grants(approval.tenant_id, approval.project_id, approval.agent_id)}
    return holders or None


def can_decide(approval: Approval, *, principal_id: str, own_tenant_admin: bool) -> bool:
    """Whether ``principal_id`` decides this request now (its ``deciders``; the person may also be an approver)."""
    is_person = bool(principal_id) and principal_id == approval.principal_id
    if approval.awaits_person:
        return is_person
    if approval.deciders == Deciders.PERSON_THEN_APPROVERS.value and is_person:
        return False  # the approvers are a gate besides the person: never the person again
    if approval.deciders == Deciders.PERSON_OR_APPROVERS.value and is_person:
        return True
    approvers = approver_ids(approval)
    if approvers is None:
        return own_tenant_admin
    return principal_id in approvers


def approver_grant_for(approval: Approval, principal_id: str) -> Any:
    """The grant a decider reads the request on: their approver grant, or one standing for the admins' fallback."""
    from motet.core.privacy.grants import Grant, GrantKind

    for grant in _approver_grants(approval.tenant_id, approval.project_id, approval.agent_id):
        if grant.holder_id == principal_id:
            return grant
    return Grant(grant_id=approval.approval_id, tenant_id=approval.tenant_id, kind=GrantKind.APPROVER,
                 holder_id=principal_id, granted_by="", starts_at=approval.created_at,
                 project_id=approval.project_id or None)


def open_calls(approval: Approval) -> List[Dict[str, Any]]:
    """The request's calls with their arguments; only after the access check let the reader through."""
    from motet.core.privacy.sealed_record import open_content

    if not approval.sealed:
        return []
    opened = open_content(approval.sealed, key=content_key(approval.tenant_id, approval.approval_id),
                          tenant_id=approval.tenant_id, project_id=approval.project_id or "default",
                          principal_id=approval.principal_id)
    return list(opened.get("calls") or [])


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


def _audit_decision(approval: Approval, decision: Decision, actor: str, *, edited: bool, note: str,
                    remembered: int = 0, command_type: str = "") -> None:
    from motet.core.audit.events import record_api_action

    seconds = int((datetime.now(timezone.utc) - approval.created_at).total_seconds())
    detail = f"{decision.value} {', '.join(approval.tool_names)} after {seconds}s" + (" (arguments edited)" if edited else "")
    if remembered:
        detail += f" (always allowed {remembered} command pattern{'s' if remembered != 1 else ''} on the device)"
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type or _DECIDED_AUDIT[decision],
        "task_id": approval.task_id,
        "conversation_id": approval.conversation_id, "tenant_id": approval.tenant_id, "principal_id": actor,
        "project_id": approval.project_id, "metadata": {"agent_id": approval.agent_id},
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "subject_id": approval.principal_id, "grant_id": approval.approval_id, "detail": detail,
    }, strict=True)


def _waits_for_run(approval: Approval, run_id: str,
                   call_ids: Sequence[str]) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
    """What waits on a paused workflow run: a turn's checkpoint (found by the paused steps' ids), or the background
    call that runs it (where that reports). Neither, for a run on its own.

    An agent's turn stores its checkpoint just after the run pauses, and a
    call its link; a request made inside an agent's run waits a few seconds.
    """
    import time

    from motet.core.checkpoints import find_checkpoint_id_by_tool_call
    from motet.core.orchestration.turn.subagent_wait import background_link

    tries = 10 if approval.agent_id else 1
    for attempt in range(tries):
        background = background_link(approval.tenant_id, run_id)
        if background:
            return None, background
        for call_id in call_ids:
            found = find_checkpoint_id_by_tool_call(tenant_id=approval.tenant_id,
                                                    project_id=approval.project_id or "default", tool_call_id=call_id)
            if found:
                return str(found), None
        if attempt + 1 < tries:
            time.sleep(0.5)
    return None, None


def _resume_command(approval: Approval, task_id: str, observations: List[Dict[str, Any]],
                    overrides: Dict[str, Dict[str, Any]], call_ids: Sequence[str] = ()) -> Any:
    """The command that resumes what the request held up: the turn, the sub-agent (whose parent follows), or the
    workflow run (through the turn waiting on it, when there is one)."""
    # Always a root command (the expiry job may run inside another command): its own task and cancel scope.
    identity: Dict[str, Any] = {"task_id": task_id, "conversation_id": approval.conversation_id or None, "tenant_id": approval.tenant_id,
                "principal_id": approval.principal_id, "project_id": approval.project_id or "default",
                "cancel_scopes": []}
    if approval.waits == Waits.WORKFLOW.value:
        decision = "reject" if observations else "approve"
        edited = next(iter(overrides.values()), None) if overrides else None
        run_id = str(approval.workflow_run_id or approval.checkpoint_id)
        turn_checkpoint, background = _waits_for_run(approval, run_id, call_ids)
        if background:
            from motet.core.orchestration.turn.background_tools import resume_call

            command = resume_call(identity, background, run_id=run_id, decision=decision, edited=edited)
        elif turn_checkpoint:
            from motet.core.orchestration.turn.resume_agent_turn import ResumeAgentTurnData, resume_agent_turn

            note = observations[0]["content"] if observations else "approved"
            command = resume_agent_turn(**identity, data=ResumeAgentTurnData(checkpoint_id=turn_checkpoint, observations=[
                {"tool_call_id": call_id, "content": note, "decision": decision, "edited_parameters": edited}
                for call_id in call_ids], approval_id=approval.approval_id))
        else:
            from motet.core.commands.builtin.workflow import resume_workflow
            from motet.core.commands.command_data_classes import ResumeWorkflowData

            command = resume_workflow(**identity, data=ResumeWorkflowData(
                workflow_run_id=run_id, kind="confirmation",
                decision=decision, edited_parameters=edited))
        metadata = {"agent_id": approval.agent_id}
    elif approval.waits == Waits.SUBAGENT.value:
        from motet.core.orchestration.turn.subagent_wait import ResumeSubagentData, resume_subagent

        command = resume_subagent(**identity, data=ResumeSubagentData(
            checkpoint_id=approval.checkpoint_id, observations=observations, approval_id=approval.approval_id,
            parameter_overrides=overrides))
        metadata = {"agent_id": approval.agent_id, "parent_agent_id": approval.agent_id}
    else:
        from motet.core.orchestration.turn.resume_agent_turn import ResumeAgentTurnData, resume_agent_turn

        command = resume_agent_turn(**identity, data=ResumeAgentTurnData(
            checkpoint_id=approval.checkpoint_id, observations=observations, approval_id=approval.approval_id,
            parameter_overrides=overrides))
        metadata = {"agent_id": approval.agent_id}
    # The constructor fills a None parent from the running command; a resume is always a root.
    command.distributed_context.parent_command_id = None
    # The request's agent labels the resumed command's stream frames. The rules the resumed calls are held to
    # are the checkpoint's oversight agent, which the resume itself puts back (``carry_oversight_agent``).
    ctx_metadata = getattr(command.distributed_context, "metadata", None)
    if isinstance(ctx_metadata, dict) and approval.agent_id:
        ctx_metadata.update(metadata)
    return command


def _start(command: Any) -> None:
    from motet.core.distributed.task_control import register_live_task
    from motet.core.workers.command_invoker import new_global_invoker

    ctx = command.distributed_context
    register_live_task(str(ctx.task_id), tenant_id=str(ctx.tenant_id or ""), project_id=ctx.project_id,
                       principal_id=ctx.principal_id, conversation_id=ctx.conversation_id,
                       command_type=str(command.get_command_type()), root_command_id=command.command_id,
                       status="starting")
    new_global_invoker.start(command)


def _remember(approval: Approval, gated: Mapping[str, Mapping[str, Any]]) -> List[Tuple[str, str]]:
    """The ``(device, pattern)`` rules "always allow" saves for the gated commands; INVALID when there are none."""
    wanted: List[Tuple[str, str]] = []
    for call in gated.values():
        shell = call.get("shell") or {}
        for pattern in shell.get("suggested_patterns") or ():
            if shell.get("device_id") and (shell["device_id"], pattern) not in wanted:
                wanted.append((str(shell["device_id"]), str(pattern)))
    if not wanted:
        raise ApprovalError(ApprovalErrorCode.INVALID, "Nothing in this request can be always allowed: run it once or "
                                                       "refuse it")
    return wanted


def _save_rules(approval: Approval, rules: Sequence[Tuple[str, str]]) -> int:
    """Save the person's "always allow" rules; how many (each logged; the decision stands if one cannot be saved)."""
    from motet.core.devices.registry import DeviceRegistry
    from motet_sdk.shell_rules import Effect

    registry, saved = DeviceRegistry(), 0
    for device_id, pattern in rules:
        try:
            registry.add_rule(approval.tenant_id, approval.principal_id, device_id, pattern=pattern,
                              effect=Effect.ALLOW)
            saved += 1
        except (LookupError, ValueError) as exc:
            logger.warning("approval_rule_not_saved", tenant_id=approval.tenant_id, approval_id=approval.approval_id,
                           device_id=device_id, error=str(exc))
    return saved


def _person_approves(record: "ApprovalRecord", approval: Approval, actor: str, note: str,
                     remember: Sequence[Tuple[str, str]]) -> Approval:
    """The person's approval of a request the approvers decide next: recorded; the request waits on."""
    _audit_decision(approval, Decision.APPROVE, actor, edited=False, note=note, remembered=len(remember),
                    command_type=AUDIT_PERSON_APPROVED)
    if not record.person_approve(approval.tenant_id, approval.approval_id, person=actor):
        raise ApprovalError(ApprovalErrorCode.NOT_PENDING, "This request is already decided")
    _approvals_changed(approval.tenant_id)
    if remember:
        _save_rules(approval, remember)
    logger.info("approval_person_approved", tenant_id=approval.tenant_id, approval_id=approval.approval_id)
    return replace(approval, person_decided_by=actor, person_decided_at=datetime.now(timezone.utc))


def decide(tenant_id: str, approval_id: str, decision: Decision, *, actor: str,
           edits: Optional[Mapping[str, Mapping[str, Any]]] = None, note: str = "", remember: bool = False,
           redis: Any = None, start: Any = None) -> Approval:
    """Decide a pending request and resume its turn; the request as decided.

    The Audit row is written first; the row moves from pending only once
    (``ApprovalError`` NOT_PENDING for the second decider); what was approved
    is recorded for the resumed task before the turn resumes. ``edits``
    replaces the arguments of named calls the request gated (an approver's
    approval only). While the person decides (``awaits_person``), their
    approval may ``remember`` the gated commands' patterns as their rules;
    a request the approvers decide next then waits on for them.
    """
    from motet.core.privacy.sealed_record import SealedRecord

    record = get_approval_record()
    approval = record.get(tenant_id, approval_id)
    if approval is None:
        raise ApprovalError(ApprovalErrorCode.NOT_FOUND, "No such approval request")
    if not approval.pending:
        raise ApprovalError(ApprovalErrorCode.NOT_PENDING, "This request is already decided")
    if decision is Decision.APPROVE and datetime.now(timezone.utc) > approval.expires_at:
        # Past its end it is a refusal, whether or not the expiry pass has reached it (a sleeping tenant's waits for
        # the pass after its wake): nothing it gated runs outside its window.
        raise ApprovalError(ApprovalErrorCode.NOT_PENDING, "This request reached its end; it expires as a refusal")
    calls = open_calls(approval)
    gated = {c["tool_call_id"]: c for c in calls if c.get("gated")}
    by_person = approval.awaits_person and actor == approval.principal_id
    if remember and not (by_person and decision is Decision.APPROVE):
        raise ApprovalError(ApprovalErrorCode.INVALID, "Only the person's approval always allows a command")
    rules = _remember(approval, gated) if remember else []
    clean_edits: Dict[str, Dict[str, Any]] = {}
    if edits:
        if decision is not Decision.APPROVE:
            raise ApprovalError(ApprovalErrorCode.INVALID, "Only an approval edits arguments")
        if approval.deciders in (Deciders.PERSON.value, Deciders.PERSON_THEN_APPROVERS.value):
            raise ApprovalError(ApprovalErrorCode.INVALID, "A command the person approves runs as it was written")
        for call_id, params in edits.items():
            if call_id not in gated or not isinstance(params, dict):
                raise ApprovalError(ApprovalErrorCode.INVALID, f"{call_id} is not a call waiting for approval")
            if arguments_hash(params) != arguments_hash(gated[call_id].get("parameters") or {}):
                clean_edits[call_id] = dict(params)
    if clean_edits and approval.waits == Waits.WORKFLOW.value and len(gated) > 1:
        raise ApprovalError(ApprovalErrorCode.INVALID, "This request holds several workflow steps; approve it as it is")
    note = " ".join((note or "").split())[:NOTE_MAX_CHARS]
    if by_person and decision is Decision.APPROVE and approval.deciders == Deciders.PERSON_THEN_APPROVERS.value:
        return _person_approves(record, approval, actor, note, rules)
    _audit_decision(approval, decision, actor, edited=bool(clean_edits), note=note, remembered=len(rules))
    decision_sealed = None
    if clean_edits:
        decision_sealed = SealedRecord(public={}, content={"edits": clean_edits}).seal(
            key=decision_key(tenant_id, approval_id), tenant_id=tenant_id,
            project_id=approval.project_id or "default", principal_id=approval.principal_id)["sealed"]
    status = _DECIDED_STATUS[decision]
    if not record.decide(tenant_id, approval_id, status=status, decided_by=actor, note=note,
                         edited=bool(clean_edits), decision_sealed=decision_sealed):
        raise ApprovalError(ApprovalErrorCode.NOT_PENDING, "This request is already decided")
    try:
        return _after_decided(record, approval, decision, actor=actor, note=note, rules=rules, gated=gated,
                              clean_edits=clean_edits, status=status, redis=redis, start=start)
    finally:
        # Written: the request's pages refresh, with its resumed task once it is recorded.
        _approvals_changed(tenant_id)


def _approvals_changed(tenant_id: str) -> None:
    from motet.core.records.changed import records_changed

    records_changed(tenant_id, {"approvals"})


def _after_decided(record: "ApprovalRecord", approval: Approval, decision: Decision, *, actor: str, note: str,
                   rules: Sequence[Tuple[str, str]], gated: Mapping[str, Mapping[str, Any]],
                   clean_edits: Dict[str, Dict[str, Any]], status: "Status", redis: Any, start: Any) -> Approval:
    """What follows a decision that was written: the remembered rules, the resumed turn, the event."""
    tenant_id, approval_id = approval.tenant_id, approval.approval_id
    if rules:
        _save_rules(approval, rules)

    task_id = str(uuid.uuid4())
    observations: List[Dict[str, Any]] = []
    approved: Dict[str, Dict[str, str]] = {}
    refusal = REFUSED_EXPIRED if decision is Decision.EXPIRE else (
        REFUSED_BY_PERSON if actor == approval.principal_id and approval.deciders != Deciders.APPROVERS.value
        else REFUSED_BY_APPROVER)
    for call_id, call in gated.items():
        if decision is Decision.APPROVE:
            params = clean_edits.get(call_id, call.get("parameters") or {})
            approved[call_id] = {"tool_name": str(call["tool_name"]),
                                 "arguments_hash": approval_arguments_hash(str(call["tool_name"]), params),
                                 "approval_id": approval_id}
            device_id = (call.get("shell") or {}).get("device_id")
            if device_id:
                approved[call_id]["device_id"] = str(device_id)  # the device the person approved it on
        else:
            observations.append({"tool_call_id": call_id, "content": refusal + (f" Note: {note}" if note else "")})
    if approved:
        _record_decided(redis, tenant_id, task_id, approved)
    try:
        command = _resume_command(approval, task_id, observations, clean_edits, call_ids=list(gated))
        (start or _start)(command)
        record.set_resume_task(tenant_id, approval_id, task_id)
    except Exception as exc:
        # Decided and audited; the turn could not resume. Logged loudly: the person's chat waits.
        logger.error("approval_resume_failed", tenant_id=tenant_id, approval_id=approval_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        raise
    logger.info("approval_decided", tenant_id=tenant_id, approval_id=approval_id, decision=decision.value,
                edited=bool(clean_edits), resume_task_id=task_id)
    decided = replace(approval, status=status, decided_by=actor, decided_at=datetime.now(timezone.utc),
                      decision_note=note, edited=bool(clean_edits), resume_task_id=task_id)
    announce(decided, requested=False)
    return decided


def _record_decided(redis: Any, tenant_id: str, task_id: str, approved: Dict[str, Dict[str, str]]) -> None:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    client = redis or get_sync_redis_client("approvals")
    key = decided_key(tenant_id, task_id)
    client.set(key, json.dumps(list(approved.values()), separators=(",", ":")), ex=DECIDED_TTL_SECONDS)


def approval_for_task(tenant_id: Optional[str], task_id: Optional[str], tool_name: str,
                      parameters: Mapping[str, Any], *, redis: Any = None,
                      device_id: Optional[str] = None) -> Optional[str]:
    """The approval under which ``tool_name`` with exactly these arguments may run in the task; None when none.

    Read by the running seat. A command approved for one of the person's
    devices runs only there: the broker passes the ``device_id`` it chose.
    """
    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.utils.redis_decode import redis_text

    if not tenant_id or not task_id:
        return None
    raw = (redis or get_portal_redis_client("approvals")).get(decided_key(tenant_id, task_id))
    if raw is None:
        return None
    wanted = approval_arguments_hash(tool_name, parameters)
    for entry in json.loads(redis_text(raw)):
        if entry.get("tool_name") != tool_name or entry.get("arguments_hash") != wanted:
            continue
        if device_id is not None and entry.get("device_id") and entry["device_id"] != device_id:
            continue
        return str(entry.get("approval_id") or "")
    return None


def approved_for_task(tenant_id: Optional[str], task_id: Optional[str], tool_name: str,
                      parameters: Mapping[str, Any], *, redis: Any = None) -> bool:
    """Whether ``tool_name`` with exactly these arguments was approved for the task (read by the running seat)."""
    return approval_for_task(tenant_id, task_id, tool_name, parameters, redis=redis) is not None


def mark_seen(tenant_id: str, approval_ids: Sequence[str]) -> None:
    """A client of the person's has shown these requests: their device is not told about them."""
    if approval_ids:
        get_approval_record().mark_seen(tenant_id, list(approval_ids))


def _device_of(approval: Approval) -> Optional[str]:
    for call in open_calls(approval):
        device_id = (call.get("shell") or {}).get("device_id") if call.get("gated") else None
        if device_id:
            return str(device_id)
    return None


def notify_unseen(*, now: Optional[datetime] = None, start: Any = None) -> Dict[str, int]:
    """Tell the person, on their device, about each request of theirs no client showed (once each); the counts.

    The marks are Postgres columns, so the pass reads no tenant's Valkey. A
    request in a tenant whose Valkey sleeps is left unmarked for the first
    pass after its wake (``waiting_asleep``): the notice goes to that
    tenant's device broker seat, and a pass never wakes a tenant.
    """
    from motet.core.commands.builtin.devices import DeviceNotifyData, device_notify
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_tenant

    record = get_approval_record()
    moment = now or datetime.now(timezone.utc)
    sent = skipped = failed = waiting_asleep = 0
    waiting = record.awaiting_person(moment - timedelta(seconds=NOTIFY_AFTER_SECONDS), limit=NOTIFY_BATCH)
    awake = set(awake_only({a.tenant_id for a in waiting}))
    for approval in waiting:
        tenant_id, approval_id = approval.tenant_id, approval.approval_id
        if tenant_id not in awake:
            waiting_asleep += 1
            continue
        try:
            device_id = _device_of(approval)
            if device_id is None:
                record.mark_notified(tenant_id, approval_id)  # nothing to tell
                skipped += 1
                continue
            command = device_notify(task_id=str(uuid.uuid4()), tenant_id=tenant_id, principal_id=approval.principal_id,
                                    project_id=approval.project_id or "default", data=DeviceNotifyData(
                                        device_id=device_id, title=NOTIFY_TITLE,
                                        body=NOTIFY_BODY.format(tools=", ".join(approval.tool_names))))
            command.distributed_context.parent_command_id = None
            if start is not None:
                start(command)
            else:
                from motet.core.workers.command_invoker import new_global_invoker

                new_global_invoker.start(command)  # a notice, not a task of the person's: no live task row
            # Marked once sent, so a notice that could not be sent is tried at the next run (the job runs alone).
            record.mark_notified(tenant_id, approval_id)
            sent += 1
        except Exception as exc:
            if skipped_tenant(exc, what="approvals.notify", tenant_id=tenant_id):
                waiting_asleep += 1
                continue
            failed += 1
            logger.error("approval_notify_failed", tenant_id=tenant_id, approval_id=approval_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
    if sent or failed:
        logger.info("approvals_notified", sent=sent, skipped=skipped, failed=failed, waiting_asleep=waiting_asleep)
    return {"sent": sent, "skipped": skipped, "failed": failed, "waiting_asleep": waiting_asleep}


def expire_due(*, now: Optional[datetime] = None, start: Any = None) -> Dict[str, int]:
    """Expire pending requests past their end as refusals, resuming each turn; the counts."""
    from motet.core.distributed.tenant_valkey_sleep import awake_only

    moment = now or datetime.now(timezone.utc)
    expired = failed = waiting_asleep = 0
    due = list(get_approval_record().due(moment))
    awake = set(awake_only({a.tenant_id for a in due}))
    for approval in due:
        if approval.tenant_id not in awake:
            # Its Valkey sleeps: the turn it resumes is that tenant's; the first pass after its wake expires it.
            waiting_asleep += 1
            continue
        try:
            decide(approval.tenant_id, approval.approval_id, Decision.EXPIRE, actor="system", start=start)
            expired += 1
        except ApprovalError:
            continue  # decided meanwhile
        except Exception as exc:
            failed += 1
            logger.error("approval_expiry_failed", tenant_id=approval.tenant_id, approval_id=approval.approval_id,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
    return {"expired": expired, "failed": failed, "waiting_asleep": waiting_asleep}


__all__ = [
    "APPROVAL_HOURS", "AUDIT_APPROVED", "AUDIT_EXPIRED", "AUDIT_PERSON_APPROVED", "AUDIT_REJECTED", "AUDIT_REQUESTED",
    "Approval", "ApprovalError", "ApprovalErrorCode", "ApprovalRecord", "DENIED", "Deciders", "Decision",
    "Metrics", "NEEDS_APPROVAL", "NEEDS_PERSON", "NOTICE", "NOTICE_PERSON", "NOTICE_PERSON_CALL",
    "NOTICE_PERSON_CALL_THEN_APPROVERS", "NOTICE_PERSON_THEN_APPROVERS", "PostgresApprovalRecord",
    "REFUSED_BY_PERSON", "Status", "VIEW_ACTION", "Waits", "announce", "approval_arguments_hash", "approval_frame",
    "approved_for_task", "approval_for_task", "notice_for", "approver_grant_for", "approver_ids", "arguments_hash", "call_target", "can_decide", "decide", "decided_key",
    "NOTIFY_AFTER_SECONDS", "expire_due", "get_approval_record", "mark_seen",
    "notify_unseen", "open_calls", "record_slot", "request_approval", "row_from_request_event",
    "stream_key", "with_target_parameters", "write_requests",
]
