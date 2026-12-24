"""
Motet - Command audit events: what each side of a command reports

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Every command leaves up to three audit events on its tenant's audit
    stream (``{tid}:audit:events``): ``dispatched`` from the side that
    enqueues it, ``started`` and ``finished`` from the worker that runs it.
    A platform consumer (``motet.core.audit.ingest``) folds them into one
    Postgres row per command. Workers and seats only append to Valkey;
    they never hold a database credential.

    An event names the command (id, type, task, conversation, parent,
    root), who it is for (tenant, principal), where it ran (worker), when
    (the envelope's ``created_at``, which keys the row, and the event
    time), how it ended (status, error class, duration, resume epoch), and
    what it acted on by name (the tool or workflow, ``command_subject``, and
    the agent loop round that issued it), so the task flow can label a step
    without its content. A model call names the provider and model it
    resolved (``note_model``, from the model command's body while its
    recorder is ``active``); other commands carry the model settings their
    envelope inherited. Payloads, results, prompts, tool arguments and
    credentials are never in an event.

Dependencies:
    - os: ``MOTET_AUDIT_ENABLED`` and ``MOTET_AUDIT_STREAM_MAXLEN``, read per
      call (``Config`` documents them; building it per dispatch is too slow)
    - motet.core.distributed.tenant_keys: ``tenant_key`` for the stream name
    - motet.core.distributed.redis_manager: the sync client on the
      publisher loop, the portal-aware client on the executing side

Usage:
    from motet.core.audit.events import emit_dispatched, CommandAuditRecorder

    await emit_dispatched(command_data, queue_name="worker.core_ab12")
    recorder = CommandAuditRecorder.from_transport(command_data)
    recorder.started()
    with recorder.active():
        ...  # the body; a model command calls note_model(provider, model_name)
    recorder.finished(outcome)

Notes:
    - Emission never fails or delays a command beyond one XADD: errors are
      logged (at most once a minute) and swallowed.
    - ``MOTET_AUDIT_ENABLED=false`` turns emission off.
    - Each stream is capped (``MOTET_AUDIT_STREAM_MAXLEN``, approximate) so
      a stack whose consumer is down cannot grow it without bound. The
      Valkey gateway reads the same setting (``stream_maxlen``): a seat's
      XADD may trim the stream no shorter.
    - A tenantless command is recorded under ``platform``.
    - Any row whose tenant's Valkey answers ``ASLEEP`` (asleep or going to
      sleep, written by code that is no work of that tenant, so it never
      wakes it) goes to the platform's stream for tenants' rows
      (``platform:audit:events:tenants``, ``tenant_actions_stream_key``),
      which the ingest writes to that tenant's record. That is every
      emitter here: ``record_api_action`` (an admin's access row, an
      approval's row, the idle sweep's end of a lapsed keep-awake, the
      people sweep's invited roles), the other ``record_*`` rows and the
      command recorder's events. A strict row is written there as
      strictly, so the action it records goes ahead; any other failure of
      the tenant's write fails a strict row as before.
    - An API action may carry ``detail`` (a reason an admin gave, at most
      500 characters); it is the only free text on a row and never holds
      data the action read.
    - When a command finishes while a case's diagnostics part covers its
      scope, the recorder also appends its activity record entry (its data
      and outcome sealed; ``motet.core.activity.record``), from the command
      it noted. A tool call or a turn where the organization keeps the
      action record (``motet.core.oversight.action_record``) appends its
      actions entry, naming the approval it ran under (``note_approval``,
      from ``core.tool_execution``'s policy check).
    - A read of a person's content by anyone but them is an access row
      (``motet.core.privacy.access.record_access``): an API action whose
      ``subject_id``, ``access_basis``, ``grant_id`` and ``item_ref`` say
      whose content, why and which item.
    - A credential a bundle's code reads is a row of its own
      (``record_credential_read``): type ``credential_read:<key>``, the
      reading command as its parent, never the value.
    - A use of a person's lockbox entry is a row of its own
      (``record_entry_use``): type ``credential_read:lockbox:<entry>``,
      ``side`` what used it (``mcp:<server>``), the person as its
      principal, and the entry, its kind and whether it is the project's
      own in ``detail``; never the value. Written before the value is
      handed over, strictly: a use that cannot be recorded does not happen.
    - A bundle's project fact written, approved or rejected, and an
      admin's forget of a bundle's project facts, is a row of its own
      (``record_project_fact_action``, ``memory.project_fact_*``): task
      ``bundle:<name>``, the fact's id, kind, subject and state in
      ``detail``, never its text; written before the action, strictly.
    - Deleting a person's data in a project redacts them on that project's
      rows (``redact_principal``): an event on the tenant's stream and the
      platform's stream for tenants' rows that the ingest applies in order,
      replacing their id with ``redacted_principal_id`` (``redacted-`` and 32
      hex characters of a SHA-256 over the tenant and the id) wherever they
      are the actor or the subject, on rows written before it.
"""

from __future__ import annotations

import json
import os
from motet.core.utils.redis_decode import redis_text
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, Mapping, Optional

import structlog
from motet.core.utils.env import env_flag, env_int
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

AUDIT_STREAM_LOGICAL = "audit:events"
EVENT_VERSION = "1"
_CLIENT_ID = "audit"
DEFAULT_STREAM_MAXLEN = 50000

STATUS_DISPATCHED = "dispatched"
STATUS_STARTED = "started"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_SUSPENDED = "suspended"

#: The commands that call a model: their row names the model the call used (``note_model``), not the
#: model settings their envelope inherited from the turn that dispatched them.
MODEL_COMMAND_TYPES = frozenset({"core.model_inference", "core.model_stream", "core.image_generation"})

_warn_lock = threading.Lock()
_last_warning = 0.0
#: The recorder of the command slice running in this context (``CommandAuditRecorder.active``).
_ACTIVE_RECORDER: "ContextVar[Optional[CommandAuditRecorder]]" = ContextVar("motet_audit_recorder", default=None)


def audit_enabled() -> bool:
    """``MOTET_AUDIT_ENABLED`` (default on). Read from the environment: this runs on every dispatch."""
    return env_flag("MOTET_AUDIT_ENABLED", default=True)


def stream_maxlen() -> int:
    """How many entries an audit stream keeps (``MOTET_AUDIT_STREAM_MAXLEN``, approximate); every writer passes it
    with its XADD, and the Valkey gateway refuses a seat's XADD that would trim the stream shorter."""
    return max(1000, env_int("MOTET_AUDIT_STREAM_MAXLEN", DEFAULT_STREAM_MAXLEN))


def audit_stream_key(tenant_id: str) -> str:
    """``{tid}:audit:events``; a tenantless command is recorded under ``platform``."""
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, tenant_key

    return tenant_key(normalize_tenant_id(tenant_id) or PLATFORM_TENANT_ID, AUDIT_STREAM_LOGICAL)


#: The platform's stream of rows for tenants whose Valkey sleeps (``tenant_actions_stream_key``).
TENANT_ACTIONS_STREAM_LOGICAL = "audit:events:tenants"


def tenant_actions_stream_key() -> str:
    """``platform:audit:events:tenants``: the rows a platform pass writes for a tenant whose Valkey sleeps.

    One stream on the platform's Valkey, written only by platform code; each
    entry names its own tenant, and the ingest writes it to that tenant's
    record (``ingest.TENANT_ACTIONS``).
    """
    from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, tenant_key

    return tenant_key(PLATFORM_TENANT_ID, TENANT_ACTIONS_STREAM_LOGICAL)


def _warn_due() -> bool:
    """True at most once a minute: whether a failed emit should log its warning now."""
    global _last_warning
    now = time.time()
    with _warn_lock:
        if now - _last_warning < 60:
            return False
        _last_warning = now
    return True


def _envelope(command_data: Any) -> Dict[str, Any]:
    """The transport envelope of a serialized command; {} when it cannot be read."""
    try:
        data = json.loads(command_data) if isinstance(command_data, (str, bytes)) else command_data
        envelope = (data or {}).get("envelope") if isinstance(data, dict) else None
        return envelope if isinstance(envelope, dict) else {}
    except ValueError:
        return {}


def _identity_fields(envelope: Mapping[str, Any]) -> Dict[str, str]:
    from motet.core.commands.distributed_types import AGENTIC_LOOP_ITERATION_META_KEY

    raw_metadata = envelope.get("metadata")
    metadata: Mapping[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
    parent = redis_text(envelope.get("parent_command_id"))
    command_id = redis_text(envelope.get("command_id"))
    command_type = redis_text(envelope.get("command_type"))
    # A model call's model is the one it resolved (``note_model``, on its final event); the
    # model settings in its envelope are the dispatching turn's request, which it may not use.
    inherited_model = command_type not in MODEL_COMMAND_TYPES
    return {
        "v": EVENT_VERSION,
        "command_id": command_id,
        "command_type": command_type,
        "task_id": redis_text(envelope.get("task_id")),
        "conversation_id": redis_text(envelope.get("conversation_id")),
        "tenant_id": redis_text(envelope.get("tenant_id")),
        "principal_id": redis_text(envelope.get("principal_id")),
        "project_id": redis_text(envelope.get("project_id")),
        "parent_command_id": parent,
        # A command with no parent is its own root; a child's root is filled
        # in at ingest from its parent's row when that row exists.
        "root_command_id": "" if parent else command_id,
        "created_at": redis_text(envelope.get("created_at")),
        "agent_id": redis_text(metadata.get("agent_id")),
        "model_provider": redis_text(metadata.get("model_provider")) if inherited_model else "",
        "model_name": redis_text(metadata.get("model_name")) if inherited_model else "",
        "loop_iteration": redis_text(metadata.get(AGENTIC_LOOP_ITERATION_META_KEY)),
    }


#: The agent a turn that names none runs (``AgentRegistry.resolve_id``).
DEFAULT_TURN_AGENT = "core.default"


def command_subject(command: Any) -> Dict[str, str]:
    """What a built command acts on, by name: the tool it runs, the workflow, a turn's agent. Metadata, never arguments."""
    data = getattr(command, "data", None)
    command_type = command.get_command_type() if hasattr(command, "get_command_type") else ""
    subject: Dict[str, str] = {}
    tool_name = getattr(data, "tool_name", None)
    if command_type.endswith("tool_execution") and tool_name:
        subject["tool_name"] = str(tool_name)
    workflow_id = getattr(data, "workflow_id", None)
    if "workflow" in command_type and workflow_id:
        subject["workflow_id"] = str(workflow_id)
    if command_type.endswith("agent_turn"):
        # The turn's own agent: its envelope's metadata often names none (a chat turn's does not).
        # An empty one is the default agent, as the agent registry resolves it.
        subject["agent_id"] = str(getattr(data, "agent_id", None) or "").strip() or DEFAULT_TURN_AGENT
    return subject


def note_model(provider: Any, model_name: Any) -> None:
    """Note the provider and model a model command resolved on its own audit row (metadata, never content).

    Called from the model command's body; a no-op outside a model command's
    slice or with the audit record off. The final event carries it.
    """
    recorder = _ACTIVE_RECORDER.get()
    if recorder is None or not recorder.enabled:
        return
    if recorder.envelope.get("command_type") not in MODEL_COMMAND_TYPES:
        return
    recorder.subject.update({"model_provider": redis_text(provider), "model_name": redis_text(model_name)})


def note_approval(approval_id: Any) -> None:
    """Note the approval the running tool call ran under (the action record names it); a no-op outside a slice."""
    recorder = _ACTIVE_RECORDER.get()
    if recorder is not None and approval_id:
        recorder.note_approval(redis_text(approval_id))


def dispatched_event(envelope: Mapping[str, Any], *, queue_name: str) -> Dict[str, str]:
    fields = _identity_fields(envelope)
    from motet.core.distributed.tenant_keys import parse_worker_stream

    parsed = parse_worker_stream(queue_name)
    target = parsed[1] if parsed else ""
    fields.update({"event": STATUS_DISPATCHED, "at": repr(time.time()), "side": "dispatch", "worker_id": target, "queue": queue_name})
    return fields


# The longest ``detail`` an API action's row keeps (whitespace collapsed).
DETAIL_MAX_CHARS = 500
#: An access row's fields: whose content was read, on what basis, under which grant, which item.
ACCESS_FIELDS = ("subject_id", "access_basis", "grant_id", "item_ref")


def record_api_action(envelope: Mapping[str, Any], *, strict: bool = False) -> None:
    """Append one completed event for an action the API itself took (e.g. an admin's cross-tenant read).

    ``envelope`` carries the same keys a command envelope does (command_id,
    command_type, tenant_id, principal_id, created_at, ...) and may carry
    ``detail``, a short note kept on the row (an admin's reason), and an
    access row's ``ACCESS_FIELDS`` (whose content, on what basis, under
    which grant, which item). Never raises unless ``strict``: then a failed
    append raises, for an action that must not happen unrecorded (a read of
    a person's content by anyone but them).
    """
    if not audit_enabled():
        return
    fields = _identity_fields(envelope)
    fields.update({"event": STATUS_COMPLETED, "at": repr(time.time()), "side": "api", "worker_id": ""})
    fields.update({name: redis_text(envelope.get(name)) for name in ACCESS_FIELDS if envelope.get(name)})
    detail = " ".join(redis_text(envelope.get("detail")).split())[:DETAIL_MAX_CHARS]
    if detail:
        fields["detail"] = detail
    _emit_sync(fields, strict=strict)


CREDENTIAL_READ_PREFIX = "credential_read:"


def record_credential_read(motet: Any, *, credential_key: str, found: bool, method: str) -> None:
    """Append one row for a credential a bundle's code read: the name and who read it, never the value.

    The row is a child of the reading command (``parent_command_id``), whose
    own row names the bundle; its type is ``credential_read:<credential key>``
    and ``error_class`` is ``Absent`` when the vault had nothing. Never raises.
    """
    if not audit_enabled():
        return
    try:
        import uuid
        from datetime import datetime, timezone

        from motet.core.commands.context.state import running_bundle_id

        bundle_id = str(running_bundle_id(motet) or "")
        tenant_id = redis_text(getattr(motet, "tenant_id", ""))
        fields = {
            "v": EVENT_VERSION,
            "command_id": str(uuid.uuid4()),
            "command_type": f"{CREDENTIAL_READ_PREFIX}{credential_key}",
            "task_id": redis_text(getattr(motet, "task_id", "")),
            "conversation_id": redis_text(getattr(motet, "conversation_id", "")),
            "tenant_id": tenant_id,
            "principal_id": redis_text(getattr(motet, "principal_id", "")),
            "project_id": redis_text(getattr(motet, "project_id", "")),
            "parent_command_id": redis_text(getattr(motet, "command_id", "")),
            "root_command_id": "",
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "agent_id": "", "model_provider": "", "model_name": "",
            "event": STATUS_COMPLETED, "at": repr(time.time()), "side": f"bundle:{bundle_id}",
            "worker_id": redis_text(os.environ.get("MOTET_WORKER_ID", "")),
            "error_class": "" if found else "Absent",
        }
        _emit_sync(fields)
        logger.info("bundle_credential_read", bundle_id=bundle_id, credential_key=credential_key, method=method,
                    found=found, tenant_id=tenant_id, command_id=fields["parent_command_id"])
    except Exception as exc:
        if _warn_due():
            logger.warning("audit_emit_failed", side="credential_read", error=str(exc), error_type=type(exc).__name__)


#: A lockbox entry's use: ``credential_read:lockbox:<entry>``.
ENTRY_USE_PREFIX = f"{CREDENTIAL_READ_PREFIX}lockbox:"


def record_entry_use(
    *, tenant_id: str, principal_id: str, project_id: str, entry: str, kind: str, consumer: str, scope: str = "",
    parent_command_id: str = "", task_id: str = "", conversation_id: str = "", consumer_version: str = "",
    schedule_id: str = "", owner: str = "", keep_awake: str = "", keep_awake_by: str = "",
) -> None:
    """One row for a use of a lockbox entry: which entry, its kind, what used it and whose it is.

    ``keep_awake`` is the kept-awake workspace seat a platform renewal read
    the entry for, with no command running, and ``keep_awake_by`` the
    person whose keep-awake it is: ``detail`` carries
    ``keep_awake=<seat_id> keep_awake_by=<principal>``. Such a row names no
    command (its ``task_id`` and ``parent_command_id`` are empty): the
    renewal's authority is the keep-awake, not the command that made the hold.

    ``owner`` is ``organization`` for an organization's own entry: then
    ``principal_id`` is the principal it was used as (a service principal
    an admin shared it with, or ``_org`` for a server that acts as the
    organization) and ``detail`` carries ``owner=organization``. Left
    empty, the entry is the person's own.

    ``principal_id`` is the person the work runs as (the entry's owner),
    ``side`` the consumer (``mcp:<server>``, ``bundle:<bundle>``, or the agent's own code:
    ``conversation:<id>``, ``workspace:<id>``, ``conversations``), ``project_id`` the project it
    was used in, and ``detail`` the entry, its kind, ``scope`` (the
    project's own entry, or the one for every project) and, for a bundle,
    the installed version that read it (``consumer_version``) and, for a read made in a
    schedule's fire, the schedule (``schedule_id``); never the value.
    Written before the value is handed over, and a failed append raises,
    so an entry is never used unrecorded.
    """
    if not audit_enabled():
        return
    import uuid
    from datetime import datetime, timezone

    parts = [f"entry={entry}", f"kind={kind}", f"consumer={consumer}", f"scope={scope}" if scope else "",
             f"version={consumer_version}" if consumer_version else "",
             f"schedule={schedule_id}" if schedule_id else "", f"owner={owner}" if owner else "",
             f"keep_awake={keep_awake}" if keep_awake else "",
             f"keep_awake_by={keep_awake_by}" if keep_awake_by else ""]
    fields = {
        "v": EVENT_VERSION,
        "command_id": str(uuid.uuid4()),
        "command_type": f"{ENTRY_USE_PREFIX}{entry}",
        "task_id": redis_text(task_id),
        "conversation_id": redis_text(conversation_id),
        "tenant_id": redis_text(tenant_id),
        "principal_id": redis_text(principal_id),
        "project_id": redis_text(project_id),
        "parent_command_id": redis_text(parent_command_id),
        "root_command_id": "",
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "agent_id": "", "model_provider": "", "model_name": "",
        "event": STATUS_COMPLETED, "at": repr(time.time()), "side": redis_text(consumer),
        "worker_id": redis_text(os.environ.get("MOTET_WORKER_ID", "")),
        "detail": " ".join(" ".join(p for p in parts if p).split())[:DETAIL_MAX_CHARS],
    }
    _emit_sync(fields, strict=True)
    logger.info("lockbox_entry_use_recorded", entry=entry, kind=kind, consumer=consumer, scope=scope,
                tenant_id=tenant_id, principal_id=principal_id, project_id=project_id, owner=owner or "person")


MEMORY_PROJECT_FACT_WRITTEN = "memory.project_fact_written"
MEMORY_PROJECT_FACT_APPROVED = "memory.project_fact_approved"
MEMORY_PROJECT_FACT_REJECTED = "memory.project_fact_rejected"
MEMORY_PROJECT_FACTS_FORGOTTEN = "memory.project_facts_forgotten"
#: A project-fact action's row names the bundle as ``task_id`` ``bundle:<name>``.
MEMORY_BUNDLE_TASK_PREFIX = "bundle:"


def record_project_fact_action(
    action: str, *, tenant_id: str, project_id: str, actor_id: str, bundle_id: str, fact_id: str = "",
    kind: str = "", subject: str = "", state: str = "", count: Optional[int] = None, side: str = "api",
    parent_command_id: str = "",
) -> None:
    """One row for a bundle's project fact: written, approved, rejected, or forgotten by bundle.

    ``task_id`` is ``bundle:<bundle>``, ``principal_id`` the actor (the
    person the bundle ran for, or the admin), and ``detail`` the fact's id,
    kind, subject and state (or the count forgotten); never the fact's
    text. The row is written before the action and a failed append raises,
    so a project fact is never written, approved or rejected unrecorded.
    """
    if not audit_enabled():
        return
    import uuid
    from datetime import datetime, timezone

    parts = [f"fact={fact_id}" if fact_id else "", f"kind={kind}" if kind else "",
             f"subject={subject}" if subject else "", f"state={state}" if state else "",
             f"count={count}" if count is not None else ""]
    fields = {
        "v": EVENT_VERSION,
        "command_id": str(uuid.uuid4()),
        "command_type": action,
        "task_id": f"{MEMORY_BUNDLE_TASK_PREFIX}{bundle_id}",
        "conversation_id": "",
        "tenant_id": redis_text(tenant_id),
        "principal_id": redis_text(actor_id),
        "project_id": redis_text(project_id),
        "parent_command_id": redis_text(parent_command_id),
        "root_command_id": "",
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "agent_id": "", "model_provider": "", "model_name": "",
        "event": STATUS_COMPLETED, "at": repr(time.time()), "side": side,
        "worker_id": redis_text(os.environ.get("MOTET_WORKER_ID", "")),
    }
    detail = " ".join(" ".join(p for p in parts if p).split())[:DETAIL_MAX_CHARS]
    if detail:
        fields["detail"] = detail
    _emit_sync(fields, strict=True)
    logger.info("memory_project_fact_action_recorded", action=action, tenant_id=tenant_id, project_id=project_id,
                bundle_id=bundle_id, fact_id=fact_id, kind=kind, state=state)


ARTIFACT_SHARED = "artifact.shared"
ARTIFACT_UNSHARED = "artifact.unshared"
WORKFLOW_SHARED = "workflow.shared"
WORKFLOW_UNSHARED = "workflow.unshared"


def record_share_action(
    action: str, *, tenant_id: str, project_id: str, actor_id: str, subject_kind: str, subject_id: str,
    owner_id: str = "", side: str = "api", parent_command_id: str = "",
) -> None:
    """One row for a thing shared with its project or no longer shared: who did it, which thing, whose thing.

    ``detail`` names the thing (``artifact=<id>``, ``workflow=<id>``) and its
    owner; never its name or content. Written before the change, and a
    failed append raises, so nothing is shared or unshared unrecorded.
    """
    if not audit_enabled():
        return
    import uuid
    from datetime import datetime, timezone

    fields = {
        "v": EVENT_VERSION,
        "command_id": str(uuid.uuid4()),
        "command_type": action,
        "task_id": "",
        "conversation_id": "",
        "tenant_id": redis_text(tenant_id),
        "principal_id": redis_text(actor_id),
        "project_id": redis_text(project_id),
        "parent_command_id": redis_text(parent_command_id),
        "root_command_id": "",
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "agent_id": "", "model_provider": "", "model_name": "",
        "event": STATUS_COMPLETED, "at": repr(time.time()), "side": side,
        "worker_id": redis_text(os.environ.get("MOTET_WORKER_ID", "")),
        "detail": f"{subject_kind}={subject_id} owner={owner_id}"[:DETAIL_MAX_CHARS],
    }
    _emit_sync(fields, strict=True)
    logger.info("share_action_recorded", action=action, tenant_id=tenant_id, project_id=project_id,
                subject_kind=subject_kind, subject_id=subject_id, actor_id=actor_id)


#: A stream event that replaces a person's id on their rows (``redact_principal``), not a command's event.
KIND_REDACT_PRINCIPAL = "redact_principal"
REDACTED_PREFIX = "redacted-"


def redacted_principal_id(tenant_id: str, principal_id: str) -> str:
    """The stable one-way stand-in for ``principal_id`` on the tenant's redacted rows.

    The same person in the same tenant always gets the same value, so their
    redacted rows still group together, and anyone who knows the id can find
    them; the id cannot be read back from it.
    """
    import hashlib

    digest = hashlib.sha256(f"{tenant_id}\x00{principal_id}".encode("utf-8")).hexdigest()
    return f"{REDACTED_PREFIX}{digest[:32]}"


def redact_principal(tenant_id: str, project_id: str, principal_id: str) -> str:
    """Replace ``principal_id`` with its redacted stand-in on the project's audit rows written before now.

    The redaction is an event the ingest applies in stream order, so a row
    still waiting in the stream is written first and redacted with the
    rest. It goes on both streams that carry the tenant's rows (its own, and
    the platform's for rows written while its Valkey slept), each applying it
    to what came before it there. Rows where the person is the actor
    (``principal_id``) and rows about them (``subject_id``, ``item_ref``
    ``person:<id>``) are both redacted. Raises when it cannot be appended: a
    deletion that silently kept the id would break its promise. Returns the
    stand-in.
    """
    from datetime import datetime, timezone

    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    tenant = normalize_tenant_id(tenant_id)
    if not (tenant and project_id and principal_id):
        raise ValueError("a redaction names a tenant, a project and a person")
    fields = {
        "v": EVENT_VERSION, "kind": KIND_REDACT_PRINCIPAL, "tenant_id": tenant, "project_id": project_id,
        "principal_id": principal_id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }
    client = get_portal_redis_client(_CLIENT_ID)
    try:
        client.xadd(audit_stream_key(tenant), fields, maxlen=stream_maxlen(), approximate=True)
    except Exception as exc:
        if not is_asleep_error(exc):
            raise
    client.xadd(tenant_actions_stream_key(), fields, maxlen=stream_maxlen(), approximate=True)
    logger.info("audit_principal_redaction_recorded", tenant_id=tenant, project_id=project_id)
    return redacted_principal_id(tenant, principal_id)


def outcome_status(outcome: Optional[Mapping[str, Any]]) -> tuple:
    """(status, error_class) for what the execute body returned; None means it raised."""
    if outcome is None:
        return STATUS_FAILED, "UnhandledError"
    status = str(outcome.get("status") or "")
    if status == "suspended":
        return STATUS_SUSPENDED, ""
    if outcome.get("cancelled"):
        return STATUS_CANCELLED, ""
    if status == "error":
        return STATUS_FAILED, str(outcome.get("error_type") or "Error")
    inner = outcome.get("result")
    if isinstance(inner, dict) and inner.get("status") == "error":
        raw_error = inner.get("error")
        err: Mapping[str, Any] = raw_error if isinstance(raw_error, dict) else {}
        return STATUS_FAILED, str(err.get("type") or "Error")
    return STATUS_COMPLETED, ""


async def emit_dispatched(command_data: Any, *, queue_name: str) -> None:
    """Append the dispatch event for a command about to be enqueued (async side)."""
    if not audit_enabled():
        return
    envelope = _envelope(command_data)
    if not envelope.get("command_id"):
        return
    try:
        # The kick runs on the dedicated publisher loop; the shared async
        # client's connections belong to the Taskiq loop, so this uses the
        # thread-safe sync client (one short XADD beside the kick's own).
        from motet.core.distributed.redis_manager import get_sync_redis_client

        fields = dispatched_event(envelope, queue_name=queue_name)
        get_sync_redis_client(_CLIENT_ID).xadd(
            audit_stream_key(fields["tenant_id"]), dict(fields), maxlen=stream_maxlen(), approximate=True,  # type: ignore[arg-type]
        )
    except Exception as exc:
        if _warn_due():
            logger.warning("audit_emit_failed", side="dispatch", error=str(exc), error_type=type(exc).__name__)


def _emit_sync(fields: Dict[str, str], *, strict: bool = False) -> None:
    try:
        from motet.core.distributed.redis_manager import get_portal_redis_client
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

        client = get_portal_redis_client(_CLIENT_ID)
        try:
            client.xadd(audit_stream_key(fields["tenant_id"]), fields, maxlen=stream_maxlen(), approximate=True)
        except Exception as exc:
            if not is_asleep_error(exc):
                raise
            # The tenant's Valkey sleeps and this is no work of that tenant (a platform pass): the row goes to the
            # platform's stream for tenants' rows, which the ingest folds into the same record. Nothing wakes.
            client.xadd(tenant_actions_stream_key(), fields, maxlen=stream_maxlen(), approximate=True)
            logger.info("audit_emitted_platform_side", tenant_id=fields.get("tenant_id"),
                        command_type=fields.get("command_type"), side=fields.get("side"))
    except Exception as exc:
        if strict:
            logger.error("audit_emit_failed", side=fields.get("side"), command_type=fields.get("command_type"),
                         error=str(exc), error_type=type(exc).__name__)
            raise
        if _warn_due():
            logger.warning("audit_emit_failed", side="execute", error=str(exc), error_type=type(exc).__name__)


@dataclass
class CommandAuditRecorder:
    """The executing side's events for one command slice."""

    envelope: Dict[str, Any] = field(default_factory=dict)
    worker_id: str = ""
    started_at: float = 0.0
    enabled: bool = False
    grant_jti: str = ""
    #: What the command acts on (``command_subject``), once the command is built; sent with its final event.
    subject: Dict[str, str] = field(default_factory=dict)
    #: The built command, for the activity record's entries (its data, sealed).
    command: Any = None
    #: The approval a tool call ran under (``note_approval``), named on its action record entry.
    approval_id: str = ""

    @classmethod
    def from_transport(cls, command_data: Any, *, worker_id: str = "") -> "CommandAuditRecorder":
        enabled = audit_enabled()
        envelope = _envelope(command_data) if enabled else {}
        return cls(envelope=envelope, worker_id=worker_id, enabled=enabled and bool(envelope.get("command_id")))

    @classmethod
    def from_command(cls, command: Any, *, worker_id: str = "") -> "CommandAuditRecorder":
        """The recorder for a built command run in the calling slice (no transport envelope to read)."""
        enabled = audit_enabled()
        ctx = getattr(command, "distributed_context", None)

        def _ctx(name: str) -> Any:
            return getattr(ctx, name, None) if ctx is not None else None

        envelope: Dict[str, Any] = {
            "command_id": getattr(command, "command_id", ""),
            "command_type": command.get_command_type() if hasattr(command, "get_command_type") else "",
            "task_id": _ctx("task_id"), "conversation_id": _ctx("conversation_id"), "tenant_id": _ctx("tenant_id"),
            "principal_id": _ctx("principal_id"), "project_id": _ctx("project_id"),
            "parent_command_id": _ctx("parent_command_id"), "created_at": _ctx("created_at"),
            "metadata": _ctx("metadata") if isinstance(_ctx("metadata"), dict) else {},
        } if enabled else {}
        return cls(envelope=envelope, worker_id=worker_id, enabled=enabled and bool(envelope.get("command_id")),
                   subject=command_subject(command) if enabled else {}, command=command)

    def note_command(self, command: Any) -> None:
        """Note what the built command acts on (the dequeued path builds it after ``started``)."""
        self.command = command
        if self.enabled:
            self.subject.update(command_subject(command))

    @contextmanager
    def active(self) -> Iterator["CommandAuditRecorder"]:
        """Make this the running slice's recorder while the body runs, so ``note_model`` reaches it."""
        token = _ACTIVE_RECORDER.set(self)
        try:
            yield self
        finally:
            _ACTIVE_RECORDER.reset(token)

    def _fields(self, event: str) -> Dict[str, str]:
        fields = _identity_fields(self.envelope)
        epoch = self.envelope.get("resume_epoch")
        fields.update({
            "event": event, "at": repr(time.time()), "side": "execute", "worker_id": self.worker_id,
            "resume_epoch": redis_text(epoch if isinstance(epoch, int) and epoch > 0 else ""),
        })
        return fields

    def note_user_grant(self, grant: Any) -> None:
        """Record which user grant the slice ran under (its ``jti``; never the grant)."""
        if grant is None:
            return
        from motet.core.security.user_grant_token import unverified_claims

        self.grant_jti = redis_text(unverified_claims(grant).get("jti"))

    def started(self) -> None:
        self.started_at = time.time()
        if self.enabled:
            _emit_sync(self._fields(STATUS_STARTED))

    def finished(self, outcome: Optional[Mapping[str, Any]]) -> None:
        if not self.enabled:
            return
        status, error_class = outcome_status(outcome)
        fields = self._fields(status)
        result: Mapping[str, Any] = outcome or {}
        duration = result.get("execution_time_ms")
        if duration is None and self.started_at:
            duration = int((time.time() - self.started_at) * 1000)
        fields.update({"error_class": error_class, "duration_ms": redis_text(duration), "grant_jti": self.grant_jti,
                       **self.subject})
        if status == STATUS_SUSPENDED and result.get("resume_epoch") is not None:
            fields["resume_epoch"] = redis_text(result["resume_epoch"])
        _emit_sync(fields)
        self._record_activity(status, error_class, duration, outcome)

    def note_approval(self, approval_id: str) -> None:
        """Record the approval a tool call ran under (its action record entry names it)."""
        self.approval_id = approval_id

    def _agent_id(self, outcome: Optional[Mapping[str, Any]]) -> str:
        """The agent the action is recorded under, and whose action record scope decides whether it is kept.

        A tool call names its oversight agent: the agent whose turn it is
        part of (a sub-agent's call its parent turn's), none for a call no
        agent's turn started. A turn names its own agent: the one its
        result names, else the one it was asked for, else the one its
        command carried when it ended (a resumed turn's, from its
        checkpoint). ``agent_id`` on the envelope's metadata is a label and
        is not read.
        """
        from motet.core.activity.record import TURN_COMMAND_TYPES
        from motet.core.oversight.oversight_agent import oversight_agent_of

        if redis_text(self.envelope.get("command_type")) not in TURN_COMMAND_TYPES:
            return redis_text(oversight_agent_of(self.envelope.get("metadata")) or "")
        agent = None
        if isinstance(outcome, Mapping) and isinstance(outcome.get("result"), dict):
            data = outcome["result"].get("data")
            agent = data.get("agent_id") if isinstance(data, dict) else None
        if not agent:
            agent = getattr(getattr(self.command, "data", None), "agent_id", None)
        if not agent:
            agent = oversight_agent_of(getattr(getattr(self.command, "distributed_context", None), "metadata", None))
        return redis_text(agent or "")

    def _record_activity(self, status: str, error_class: str, duration: Any,
                         outcome: Optional[Mapping[str, Any]]) -> None:
        """The command's activity entries: diagnostics while a case's part covers it, actions where the record is on."""
        if status in (STATUS_STARTED, STATUS_SUSPENDED):
            return
        from motet.core.activity.record import (
            TOOL_COMMAND_TYPE, TURN_COMMAND_TYPES, diagnostics_for, record_action, record_command,
        )

        duration_ms = int(duration) if isinstance(duration, (int, float)) else None
        tool_name = self.subject.get("tool_name", "")
        scope = diagnostics_for(self.envelope.get("tenant_id"), self.envelope.get("project_id"))
        if scope is not None:
            record_command(self.envelope, self.command, outcome, scope=scope, status=status, error_class=error_class,
                           duration_ms=duration_ms, tool_name=tool_name)
        command_type = redis_text(self.envelope.get("command_type"))
        if command_type not in TURN_COMMAND_TYPES and command_type != TOOL_COMMAND_TYPE:
            return
        from motet.core.oversight.action_record import actions_scope
        from motet.core.oversight.tool_policy import META_TOOLS

        if command_type == TOOL_COMMAND_TYPE and (not tool_name or tool_name in META_TOOLS):
            return  # a call through core.tool_call is recorded as its target's own call
        agent_id = self._agent_id(outcome)
        actions = actions_scope(self.envelope.get("tenant_id"), self.envelope.get("project_id"), agent_id)
        if actions is None:
            return
        record_action(self.envelope, self.command, outcome, retention_days=actions.retention_days,
                      keep_content=actions.keep_content, status=status, error_class=error_class,
                      duration_ms=duration_ms, tool_name=tool_name, agent_id=agent_id,
                      approval_id=self.approval_id)


__all__ = [
    "ACCESS_FIELDS", "AUDIT_STREAM_LOGICAL", "CommandAuditRecorder", "KIND_REDACT_PRINCIPAL", "MODEL_COMMAND_TYPES",
    "REDACTED_PREFIX", "STATUS_CANCELLED",
    "STATUS_COMPLETED", "STATUS_DISPATCHED", "STATUS_FAILED", "STATUS_STARTED", "STATUS_SUSPENDED", "audit_enabled",
    "audit_stream_key", "command_subject", "dispatched_event", "emit_dispatched", "note_approval", "note_model",
    "outcome_status", "redact_principal", "redacted_principal_id",
    "record_api_action", "stream_maxlen", "TENANT_ACTIONS_STREAM_LOGICAL", "tenant_actions_stream_key",
]
