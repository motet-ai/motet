"""
Motet - MotetContext Resource Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
        Resource helpers on MotetContext: tools, memory, agents, models,
    workflows, schedules, commands, conversations, and vault. Single
    operations delegate to the matching command when task context exists.
    schedules.create(run_as=...) runs a schedule as a service principal the
    running bundle's manifest declares. events is a bound helper whose
    publish is publish_event. commands.get returns a CommandHandle:
    a command by its registered name, which do / join / apply / maybe /
    dispatch accept where they accept a function. agents.get, models.list /
    get and workflows.get return descriptors: plain dicts of JSON values.
    Every helper names its options (a call with an unknown keyword is a
    TypeError, and ``child_options`` keeps the ones a caller set); the
    bundle process interface names the same options, so a bundle's call
    carries nothing the helper does not take. Vault binds tenant,
    principal, and motet from MotetContext — callers do not pass a context
    argument — and refuses to read, store or delete
    platform credentials (platform-shared and ``platform:`` ids) and tenant
    encryption keys with PermissionError, checked on the id the vault
    would read (``get_api_key("openai")`` is ``openai_api_key``). Runtime
    code that needs one reads it through the vault client itself. In a
    bundle's code, get / store / delete_credential take a short name in the
    bundle's own space (``bundle:{bundle}:{name}``, or
    ``bundle:{bundle}:user:{principal}:{name}`` for ``scope="user"``;
    ``motet_sdk.bundle_credentials``), a required secret the manifest
    declares raises ``BundleSecretMissing`` when it is not set, and the
    tenant's shared credentials are read-only through
    get_shared_credential, get_api_key and get_bearer_token under
    ``permissions.credentials``. No method reads or changes a person's own entry (their
    sign-in, ``oauth:tokens:…``, or a token in their Lockbox,
    ``lockbox:entry:…``): every one raises PermissionError for such an id
    before any vault call, whatever a bundle's manifest declares, since
    the lockbox is the one reader of an entry. Code outside a
    bundle keeps the tenant's namespace and is refused ``bundle:`` ids.
    workflows.start dispatches a run without waiting; workflows.status
    answers its ``cmd:meta`` status and, once the worker has stored the
    run's outcome (``cmd:outcome``), its result or error.
    tools.execute returns a tool's whole result: one too large to cross the
    command queue came back as a view and is read from the tool artifact
    that holds it (no stored copy answers a tool error dict).
    Absence is data; failure is not — helpers raise on infrastructure
    errors except tools.execute (tool observation dict) and agents.list
    (local-discovery fallback). An outcome that is stored but does not open
    raises too.

Dependencies:
    - MotetContext: parent context (quoted type, no decorator import)
    - motet.core.memory.public: the one mapping to motet.memory's public models
      (motet_sdk.models Fact, StoreResult, ForgetResult), on both paths
    - structlog: agents.list fallback warning
    - Builtin commands: lazy-imported from helper methods
    - motet_sdk.bundle_credentials: a bundle's own space and its declared secrets
    - motet_sdk.vault_ids: the platform's vault ids and the refusal message,
      one copy with the SDK's local runtime stand-in

Usage:
    from motet.core.commands.context import MotetContext, get_motet_context
    from motet.core.commands.decorator import MotetContext, get_motet_context

Notes:
    - Must not import decorator at module level (avoids circular imports).
    - Builtin command imports stay lazy inside Motet*Helper methods.
    - ``motet.memory`` is the caller's facts: ``store(text, kind=,
      subject=, source=, …)`` writes a principal fact (``StoreResult``),
      ``recall(query, limit, include_superseded=)`` returns the person's
      and the project's facts most relevant first (``Fact`` list),
      ``forget(memory_ids | description= | subject=)`` deletes the
      person's facts with the supersede cascade (``ForgetResult``). Both
      paths (the command, the manager) map through
      ``motet.core.memory.public``. Unknown arguments raise ``TypeError``.
      ``scope="project"`` on ``store`` and ``forget`` (``memory:
      project_write``) reaches the running bundle's project facts through
      the manager directly (``store_bundle_project_fact``,
      ``forget_bundle_project_facts``): the bundle comes from the running
      code (``running_bundle_id``), never from an argument or a command.
      ``store_row`` writes the runtime's conversation rows (transcripts)
      with ``core.memory_store``'s checks, inline on the worker (a
      ``core.memory_store`` call only inside a resumable body, for its
      journal, unless the caller holds ``rows_written_inline()``: a
      stopped turn stores its exchange that way, since its body never
      resumes again and every command it sends is refused); it is not SDK
      surface.
    - ``motet.memory`` proxies other MemoryManager attributes for runtime
      code only: bundle code gets ``AttributeError`` (the manager has no
      permission checks), and nobody gets ``operator_forget`` (every
      principal's rows; the tenant-admin memories routes call it).
    - ``motet.conversations.search(query, limit=, since=, until=,
      include_current=)`` runs ``core.conversation_search``: passages from
      the person's own conversations in the project, as the SDK's
      ``ConversationSearchResult``. Bundle code needs
      ``conversations: read``.
    - ``motet.tools.execute`` asks ``require_tool``: the tool under
      ``tools``, and each area a core tool reaches (memory, conversations,
      artifacts, models, agents, credentials); the tools bundle code never
      runs (the schedule tools, ``core.workflow_builder``, ...) are refused
      in every mode.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Optional

import structlog

from motet.core.commands.response_models import CommandExecutionError
from motet.core.commands.utils import require_context_identity
from motet.core.tools.result_formatting import tool_result_payload, view_record
from motet.core.memory.public import (
    public_conversation_search,
    public_facts,
    public_forget_result,
    public_store_result,
)
from motet.core.distributed.tenant_keys import normalize_tenant_id
from motet_sdk.models import ConversationSearchResult, Fact, ForgetResult, StoreResult

if TYPE_CHECKING:
    from motet.core.commands.decorator import MotetContext

logger = structlog.get_logger(__name__)


def child_options(**options: Any) -> Dict[str, Any]:
    """The options a caller set: every keyword whose value is not None. A helper's named options
    default to None so the command's data class keeps its own default for each one left unset."""
    return {name: value for name, value in options.items() if value is not None}


def _is_lookup_miss(exc: BaseException) -> bool:
    """True when *exc* means the named item is absent, not that lookup failed."""
    if isinstance(exc, (KeyError, LookupError)):
        return True
    if isinstance(exc, ValueError) and "not found" in str(exc).lower():
        return True
    return False

def _on_bundle_worker() -> bool:
    """Whether this process is a hosted bundle's worker, which holds only its own bundle's parts."""
    from motet.core.bundles.hosting import worker_bundle_id

    return worker_bundle_id() is not None


def _tool_wait_seconds(timeout: Optional[float]) -> Optional[int]:
    """A tool call's ``timeout`` as a command time limit: whole seconds, at least 1; None when not set."""
    if timeout is None:
        return None
    seconds = float(timeout)
    if seconds <= 0:
        raise ValueError(f"timeout must be a positive number of seconds, got {timeout!r}")
    return max(1, math.ceil(seconds))


class MotetToolsHelper:
    """
    Helper that delegates motet.tools.execute to tool_execution command when context exists (ADR-0084).

    When MotetContext has task_id and the current command is not tool_execution, execute()
    delegates via motet.do(tool_execution, data=...). Otherwise uses registry._execute_tool_only.
    Proxies get, list, and other registry methods to the underlying registry.
    """

    __slots__ = ("_motet", "_registry")

    def __init__(self, motet: "MotetContext", registry: Any) -> None:
        self._motet = motet
        self._registry = registry

    def get(self, name: str) -> Any:
        """The registered tool by name, or None.

        Command code relies on ``name``, ``description``, ``category``,
        ``keywords``, ``priority`` and ``json_schema``; the runtime's own
        callers read the rest of the registration.
        """
        return self._registry.get(name)

    def list(self) -> Dict[str, Any]:
        """Every registered tool by name (delegates to registry.list_items)."""
        return self._registry.list_items()

    def describe(self, name: str) -> Optional[Dict[str, Any]]:
        """The tool as a descriptor of JSON values, or None."""
        from motet.core.commands.context.descriptors import tool_descriptor

        tool = self._registry.get(name)
        return tool_descriptor(tool) if tool is not None else None

    def execute(
        self,
        name: str,
        params: Dict[str, Any],
        *,
        allow: Optional[set] = None,
        deny: Optional[set] = None,
        timeout: Optional[float] = None,
        role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Execute a tool. Delegates to tool_execution command when context exists.

        Tool-level failure is returned as ``{"status": "error", "error": ...}``
        so the agentic loop can feed it back to the model. Transport and other
        infrastructure errors raise.

        ``timeout`` (seconds) is how long this call waits for the tool when it
        is delegated: it is the child ``core.tool_execution`` command's time
        limit, and a call that passes it answers ``{"status": "timeout",
        "error": ...}``. The wait ends; the tool's own run is not interrupted
        and finishes on its worker. Without it the child has what is left of
        the calling command's limit. On the inner path (below) the tool runs
        in the caller's own thread, where nothing can interrupt it: ``timeout``
        does not apply, and the limit is the tool's own and the calling
        command's.

        When allow/deny/role are provided, uses inner path only (registry._execute_tool_only)
        since ToolExecutionData does not carry those; otherwise delegates when not inside
        tool_execution and task_id is set.

        On a bundle seat an MCP tool (``mcp.*``) always goes to a tenant worker as a
        ``core.tool_execution`` command, from inside a tool call too: allow, deny and role
        are checked here first, and ``timeout`` is that command's limit as for any delegated call.
        """
        from motet.core.bundles.permissions import require_tool

        require_tool(self._motet, name, params)
        if self._goes_to_a_worker(name):
            # A bundle seat never calls an MCP server itself: a tenant worker starts the server's
            # seat and reads its credential. The caller's allow, deny and role are held here first.
            refusal = self._policy_refusal(name, allow=allow, deny=deny, role=role)
            if refusal:
                return refusal
            if not getattr(self._motet, "task_id", None):
                return {"status": "error", "error": f"{name} runs on a worker, and this call has no task to send it in"}
            return self._on_a_worker(name, params, timeout=timeout)
        # Inner path when policy args are passed (command does not accept them)
        if allow is not None or deny is not None or role is not None:
            return self._execute_inner(name, params, allow=allow, deny=deny, role=role, timeout=timeout)
        # Inside tool_execution: use inner path to avoid recursion (accept bare or core.*)
        cmd = getattr(self._motet, "_command", None)
        if cmd and getattr(cmd, "get_command_type", None):
            ct = cmd.get_command_type()
            if ct == "tool_execution" or ct == "core.tool_execution":
                return self._execute_inner(name, params, timeout=timeout)
        # Delegate to command when we have task context
        if getattr(self._motet, "task_id", None):
            return self._on_a_worker(name, params, timeout=timeout)
        return self._execute_inner(name, params, timeout=timeout)

    def _execute_inner(self, name: str, params: Dict[str, Any], *, allow: Optional[set] = None,
                       deny: Optional[set] = None, role: Optional[str] = None,
                       timeout: Optional[float] = None) -> Dict[str, Any]:
        """Run the tool in this thread through the registry; ``timeout`` cannot be applied here."""
        if timeout is not None:
            logger.debug("tool_call_timeout_not_applied", tool=name, timeout=timeout)
        return self._registry._execute_tool_only(name, params, allow=allow, deny=deny, role=role)

    def _on_a_worker(self, name: str, params: Dict[str, Any], *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Run the tool as a ``core.tool_execution`` command and return the tool's own result.

        ``timeout`` is the command's time limit: a call that passes it answers ``{"status": "timeout", ...}``.
        """
        from motet.core.commands.builtin.tool import tool_execution
        from motet.core.commands.command_data_classes import ToolExecutionData
        from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

        data = ToolExecutionData(tool_name=name, parameters=params)
        limit = _tool_wait_seconds(timeout)
        try:
            if limit is None:
                result = self._motet.do(tool_execution, data=data)
            else:
                result = self._motet.do(tool_execution, data=data, timeout_seconds=limit)
        except CommandExecutionError as e:
            # Tool failures are model-visible observations, not infra errors.
            return {"status": "error", "error": e.message or str(e)}
        except CommandDispatchError as e:
            if limit is None or e.code != DispatchErrorCode.COMMAND_TIMEOUT.value:
                raise
            logger.warning("tool_call_timeout", tool=name, timeout_seconds=limit,
                           command_id=getattr(self._motet, "command_id", None))
            return {"status": "timeout", "error": f"tool {name} did not answer within {limit} s"}
        # A result too large to cross the queue came as its view: the caller gets the stored whole.
        record = view_record(result)
        if record is not None:
            return self._whole_result(name, record)
        # Unwrap: tool_execution returns { tool_name, result, executed }
        payload = tool_result_payload(result)
        return payload if isinstance(payload, dict) else {"status": "success", "data": payload}

    def _whole_result(self, name: str, record: Dict[str, Any]) -> Dict[str, Any]:
        """The whole result a view stands in for, read from the tool artifact its record names.

        ``record`` is the command's own view record (``view_record``), never
        a key inside a tool's result. A view with no stored copy (the
        storage rules kept the tool's result out, or it is larger than the
        store takes), or whose copy is gone or does not hold a result,
        answers ``{"status": "error", ...}``: code gets the whole result or
        an error, never a part. A store that cannot be reached raises.
        """
        import json

        artifact_id = str(record.get("artifact_id") or "")
        total = record.get("total_chars")
        if not artifact_id:
            logger.warning("tool_call_whole_result_not_stored", tool=name, total_chars=total)
            return {"status": "error",
                    "error": f"{name} returned a result too large to pass back ({total} characters), and it was not stored"}
        store = getattr(self._motet, "artifact_store", None)
        payload = store.get(artifact_id) if store is not None else None
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8", errors="replace")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = None
        if not isinstance(payload, dict):
            logger.warning("tool_call_whole_result_missing", tool=name, artifact_id=artifact_id,
                           payload_type=type(payload).__name__)
            return {"status": "error",
                    "error": f"{name} returned a result too large to pass back, and its stored copy {artifact_id} "
                             "could not be read"}
        logger.info("tool_call_whole_result_read", tool=name, artifact_id=artifact_id, total_chars=total)
        return payload

    @staticmethod
    def _goes_to_a_worker(name: str) -> bool:
        """Whether ``name`` is an MCP tool and this process is a bundle seat, which serves none."""
        if not str(name or "").startswith("mcp."):
            return False
        from motet.core.bundles.hosting import worker_bundle_id

        return bool(worker_bundle_id())

    def _policy_refusal(self, name: str, *, allow: Optional[set], deny: Optional[set],
                        role: Optional[str]) -> Optional[Dict[str, Any]]:
        """The registry's answer for a tool the caller's allow, deny or role refuses; None when they pass it."""
        if deny and name in deny:
            return {"status": "denied_by_denylist", "error": "tool denied"}
        if allow is not None and name not in allow:
            return {"status": "denied_by_allowlist", "error": "tool not allowed"}
        policies = getattr(self._registry, "_role_policies", None)
        allowed_for_role = policies.get(role) if isinstance(policies, dict) and role else None
        if allowed_for_role and name not in allowed_for_role:
            return {"status": "denied_by_role", "error": "tool not allowed for role"}
        return None

    def __getattr__(self, name: str) -> Any:
        """Proxy other registry attributes (e.g. describe, estimate)."""
        return getattr(self._registry, name)


# Memory command types for inner-path detection (ADR-0084)
_MEMORY_COMMAND_TYPES = frozenset(
    {
        "memory_store",
        "memory_vector_index",
        "memory_recall",
        "memory_forget",
        "conversation_search",
    }
)


_ROWS_INLINE: ContextVar[bool] = ContextVar("motet_rows_written_inline", default=False)


@contextmanager
def rows_written_inline() -> Iterator[None]:
    """``store_row`` writes inline in this block, also inside a resumable body (no journaled command)."""
    token = _ROWS_INLINE.set(True)
    try:
        yield
    finally:
        _ROWS_INLINE.reset(token)


def _is_memory_command_type(command_type: str) -> bool:
    """True if command_type is a memory command (bare or namespaced, e.g. core.memory_store)."""
    if command_type in _MEMORY_COMMAND_TYPES:
        return True
    if "." in command_type:
        return command_type.split(".")[-1] in _MEMORY_COMMAND_TYPES
    return False


def _value(field: Any) -> Any:
    """An enum's value, or the value itself."""
    return getattr(field, "value", field)


_MEMORY_SCOPES = ("person", "project")


def _memory_scope(scope: Any) -> str:
    """``motet.memory``'s ``scope``: ``person`` (the default) or ``project``; ValueError otherwise."""
    value = str(_value(scope) or "person").strip().lower()
    if value not in _MEMORY_SCOPES:
        raise ValueError(f"memory scope is one of {', '.join(_MEMORY_SCOPES)} (got {scope!r})")
    return value


class MotetMemoryHelper:
    """
    ``motet.memory``: the caller's facts. store / recall / forget, the SDK's
    ``MemoryHelper``; ``store_row`` writes the runtime's conversation rows.

    store / recall / forget delegate to the matching memory command when
    there is task context (ADR-0084); inside a memory command, or without a
    task id, they call the memory manager directly (inner path).
    ``store_row`` runs ``core.memory_store``'s body inline, and delegates
    only inside a resumable body. Other attributes proxy
    to the manager for runtime code (never ``operator_forget``).
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    @property
    def _worker_context(self) -> Dict[str, Any]:
        return getattr(self._motet, "_worker_context", {}) or {}

    def _inside_memory_command(self) -> bool:
        cmd = getattr(self._motet, "_command", None)
        if cmd and getattr(cmd, "get_command_type", None):
            return _is_memory_command_type(cmd.get_command_type())
        return False

    def _should_delegate(self) -> bool:
        if self._inside_memory_command():
            return False
        return bool(getattr(self._motet, "task_id", None))

    def _require(self, level: str) -> None:
        from motet.core.bundles.permissions import require

        require(self._motet, "memory", level=level)

    def _manager(self) -> Any:
        manager = self._worker_context.get("memory_manager")
        if not manager:
            raise ValueError("Memory manager not available")
        return manager

    def store(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        subject: Optional[str] = None,
        source: Optional[str] = None,
        entities: Optional[List[str]] = None,
        confidence: Optional[float] = None,
        pinned: Optional[bool] = None,
        evidence_span: Optional[str] = None,
        scope: str = "person",
        safety_critical: Optional[bool] = None,
    ) -> StoreResult:
        """Remember a fact about the person in this project (``core.memory_store``).

        Returns a ``StoreResult`` (id, stored, status, superseded,
        duplicate_of). ``source`` ``admin`` is refused. ``pinned`` and
        ``safety_critical`` (an allergy, or a dietary restriction kept for a
        health or religious reason; pinned) pin the fact. ``scope="project"``
        writes the running bundle's project fact (``_store_project``).
        """
        if _memory_scope(scope) == "project":
            if source is not None or pinned is not None or safety_critical is not None:
                raise ValueError("A bundle's project fact takes no source, pinned or safety_critical: the runtime "
                                 "sets its source (bundle) and it is never pinned")
            return self._store_project(text, kind=kind, subject=subject, entities=entities, confidence=confidence,
                                       evidence_span=evidence_span)
        self._require("read_write")
        manager = self._manager()
        fact_fields = {
            "source": _value(source), "kind": _value(kind), "subject": subject, "entities": entities,
            "confidence": confidence, "pinned": pinned, "safety_critical": safety_critical,
            "evidence_span": evidence_span,
        }
        fact_fields = {k: v for k, v in fact_fields.items() if v is not None}
        if self._should_delegate():
            from motet.core.commands.builtin.memory import memory_store
            from motet.core.commands.command_data_classes import MemoryStoreData

            data = MemoryStoreData.model_validate({
                "content": text, "type": "fact", "long_term": True, "scope_type": "principal", **fact_fields,
            })
            return public_store_result(self._motet.do(memory_store, data=data))
        if fact_fields.get("source") == "admin":
            raise ValueError("source 'admin' is written only by the memories API for an organization admin")
        from motet.core.types import MemoryScopeType

        return public_store_result(manager.store_memory(
            content=text, type="fact", long_term=True, scope=MemoryScopeType.PRINCIPAL, motet_context=self._motet,
            created_by="motet.memory", **fact_fields,
        ))

    def _project_bundle(self) -> str:
        """The running bundle, which a project fact is written for; ValueError for runtime code."""
        from motet.core.commands.context.state import running_bundle_id

        self._require("project_write")
        bundle = running_bundle_id(self._motet)
        if not bundle or bundle == "core":
            raise ValueError("Project facts are written by a bundle (motet.memory with scope='project') or by an "
                             "admin in Manage; this code is not a bundle's")
        return bundle

    def _store_project(self, text: str, *, kind: Optional[str], subject: Optional[str],
                       entities: Optional[List[str]], confidence: Optional[float],
                       evidence_span: Optional[str]) -> StoreResult:
        """The running bundle's project fact (``MemoryManager.store_bundle_project_fact``).

        Needs ``memory: project_write``. The bundle is the running code's,
        never the caller's word, and the manager is called directly: no
        command takes a caller's bundle name.
        """
        bundle = self._project_bundle()
        return public_store_result(self._manager().store_bundle_project_fact(
            content=text, bundle_id=bundle, kind=_value(kind), subject=subject, entities=entities,
            confidence=confidence, evidence_span=evidence_span, motet_context=self._motet,
        ))

    def recall(self, query: str = "", limit: int = 10, *, include_superseded: bool = False) -> List[Fact]:
        """The person's and the project's facts, most relevant first; newest first without ``query`` (``core.memory_recall``)."""
        self._require("read")
        manager = self._manager()
        ranked = bool((query or "").strip())
        if self._should_delegate():
            from motet.core.commands.builtin.memory import memory_recall
            from motet.core.commands.command_data_classes import MemoryRecallData

            data = MemoryRecallData(query=query, limit=limit, include_superseded=bool(include_superseded))
            return public_facts(self._motet.do(memory_recall, data=data)["items"], ranked=ranked)
        items = manager.hybrid_retrieve(query=query, limit=limit, motet_context=self._motet,
                                        current_only=not include_superseded)
        return public_facts(items, ranked=ranked)

    def forget(
        self,
        memory_ids: Optional[List[str]] = None,
        *,
        description: Optional[str] = None,
        subject: Optional[str] = None,
        scope: str = "person",
    ) -> ForgetResult:
        """Forget the person's facts by id, ``description`` (by meaning) or ``subject`` (``core.memory_forget``).

        Returns a ``ForgetResult``: ``forgotten``, the facts they superseded
        under ``cascaded``, or the closest current facts under
        ``candidates`` when nothing matched. ``scope="project"`` forgets
        the running bundle's own project facts by id or subject.
        """
        if _memory_scope(scope) == "project":
            if description is not None:
                raise ValueError("A bundle forgets its project facts by memory_ids or subject, not by description")
            bundle = self._project_bundle()
            return public_forget_result(self._manager().forget_bundle_project_facts(
                bundle_id=bundle, memory_ids=memory_ids, subject=subject, motet_context=self._motet))
        self._require("read_write")
        manager = self._manager()
        if self._should_delegate():
            from motet.core.commands.builtin.memory import memory_forget
            from motet.core.commands.command_data_classes import MemoryForgetData

            data = MemoryForgetData(memory_ids=memory_ids, description=description, subject=subject)
            return public_forget_result(self._motet.do(memory_forget, data=data))
        return public_forget_result(manager.forget(memory_ids=memory_ids, description=description, subject=subject,
                                                   motet_context=self._motet))

    def store_row(
        self,
        content: str,
        type: str,
        *,
        metadata: Optional[Dict[str, Any]] = None,
        long_term: Optional[bool] = None,
        scope: Any = None,
        conversation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Write one conversation row (a transcript row). Runtime code only.

        Not part of the SDK and not reachable from a bundle process. It runs
        ``core.memory_store``'s body (``store_in_scope``: every check the
        command makes) inline on this worker, so the write costs no command
        round trip. Inside a resumable body it is a ``core.memory_store``
        call instead, so the body's journal replays it rather than writing
        twice, except under ``rows_written_inline()``.
        """
        from motet.core.commands.builtin.memory import memory_store, store_in_scope
        from motet.core.commands.command_data_classes import MemoryStoreData

        self._manager()
        target_cid = str(conversation_id or (metadata or {}).get("conversation_id") or "").strip() or None
        data = MemoryStoreData.model_validate({
            "content": content, "type": type, "metadata": metadata or {}, "scope_type": _value(scope),
            "long_term": long_term, "conversation_id": target_cid,
        })
        journaled = getattr(self._motet, "_continuation_state", lambda: None)() is not None
        if journaled and not self._inside_memory_command() and not _ROWS_INLINE.get():
            result = self._motet.do(memory_store, data=data)
            return result if isinstance(result, dict) else {"memory_id": result, "stored": True}
        return store_in_scope(self._motet, data)

    def __getattr__(self, name: str) -> Any:
        """Proxy other memory manager attributes (e.g. hybrid_retrieve) to runtime code; never ``operator_forget``."""
        from motet.core.commands.context.state import running_bundle_id

        if running_bundle_id(self._motet) not in (None, "core"):
            # The manager checks no permissions: bundle code has store / recall / forget.
            raise AttributeError(f"motet.memory has no {name}; bundle code uses store, recall and forget")
        if name == "operator_forget":
            # Deletes every principal's rows: only the tenant-admin memories routes call it.
            raise AttributeError("motet.memory has no operator_forget; forget deletes the caller's own memories")
        manager = self._worker_context.get("memory_manager")
        if manager is None:
            raise AttributeError(f"Memory manager not available (no attribute {name})")
        return getattr(manager, name)


class MotetAgentsHelper:
    """Facade over agent config and agent_turn command (list/get/turn)."""

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def list(self, principal_roles: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """List visible agents. Delegates to agent_list when task_id set.

        Command-transport failure falls back to in-process discovery and logs
        a warning. Other exceptions propagate.
        """
        if getattr(self._motet, "task_id", None):
            from motet.core.commands.builtin.agents import agent_list
            from motet.core.commands.command_data_classes import AgentListData
            data = AgentListData(principal_roles=principal_roles or [])
            try:
                result = self._motet.do(agent_list, data=data)
                return result.get("agents", [])
            except CommandExecutionError as exc:
                logger.warning(
                    "agents_list_fallback_local",
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
        from motet.core.agents.discovery import list_visible_agents
        return list_visible_agents(principal_roles=principal_roles, tenant_id=getattr(self._motet, "tenant_id", None))

    def get(self, agent_id: str) -> Optional[Dict[str, Any]]:
        """The agent as the row ``list`` gives for it. None only when the agent is absent.

        A bundle worker holds its own bundle's agents only, so it reads the
        tenant's list from a standard worker.
        """
        from motet.core.agents import get_agent_registry, resolve_agent_id
        from motet.core.agents.discovery import serialize_agent_config

        if _on_bundle_worker():
            wanted = {agent_id, resolve_agent_id(agent_id)}
            for row in self.list():
                if row.get("qualified_id") in wanted or row.get("agent_id") in wanted:
                    return row
            return None
        try:
            reg = get_agent_registry()
            qid = resolve_agent_id(agent_id)
            config = reg.get(qid)
        except Exception as exc:
            if _is_lookup_miss(exc):
                return None
            raise
        if config is None:
            return None
        return serialize_agent_config(config, tenant_id=getattr(self._motet, "tenant_id", None))

    def turn(self, agent_id: str, messages: List[Any], *, context: Optional[Dict[str, Any]] = None,
             overrides: Optional[Dict[str, Any]] = None) -> Any:
        """Run a turn with the named agent (``core.agent_turn``): ``context`` the caller's options
        (``TurnOptions``), ``overrides`` its model, temperature and lower limits (``TurnOverrides``)."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.agents.turn requires task context; use motet.do(agent_turn, data=...) when outside a command")
        from motet.core.orchestration.turn import agent_turn
        from motet.core.commands.command_data_classes import AgentTurnData
        data = AgentTurnData.model_validate(
            {"agent_id": agent_id, "messages": messages, "context": context, "overrides": overrides}
        )
        return self._motet.do(agent_turn, data=data)


class MotetModelsHelper:
    """Facade over model registry and model_inference/model_stream commands."""

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def list(self, provider: Optional[str] = None) -> List[Dict[str, Any]]:
        """The configured models as descriptors. Empty list means none exist.

        A bundle worker holds its own bundle's models only, so it asks a
        standard worker (``core.model_list``).
        """
        from motet.core.commands.context.descriptors import descriptors, model_descriptor
        from motet.core.models.registry import model_registry

        if _on_bundle_worker() and getattr(self._motet, "task_id", None):
            from motet.core.commands.builtin.model import model_list
            from motet.core.commands.command_data_classes import ModelListData

            return list(self._motet.do(model_list, data=ModelListData(provider=provider)).get("models") or [])
        return descriptors(model_registry.list(provider=provider), model_descriptor)

    def get(self, provider: str, name: str) -> Optional[Dict[str, Any]]:
        """The model as a descriptor. None only when the spec is absent."""
        from motet.core.commands.context.descriptors import model_descriptor
        from motet.core.models.registry import get_model_spec

        if _on_bundle_worker() and getattr(self._motet, "task_id", None):
            for row in self.list(provider=provider):
                if row.get("name") == name:
                    return row
            return None
        try:
            spec = get_model_spec(provider, name)
        except Exception as exc:
            if _is_lookup_miss(exc):
                return None
            raise
        return model_descriptor(spec) if spec is not None else None

    @staticmethod
    def _settings(provider: str, model_name: str, model_settings: Optional[Dict[str, Any]], temperature: Optional[float],
                  max_tokens: Optional[int], stop: Any, enable_thinking: Optional[bool],
                  reasoning_effort: Optional[str]) -> Dict[str, Any]:
        """The call's model settings: ``model_settings`` with the named options over it; None leaves one unset."""
        settings = dict(model_settings or {}, provider=provider, model_name=model_name)
        for name, value in (("temperature", temperature), ("max_tokens", max_tokens), ("stop", stop),
                            ("enable_thinking", enable_thinking), ("reasoning_effort", reasoning_effort)):
            if value is not None:
                settings[name] = value
        return settings

    def infer(self, provider: str, model_name: str, messages: List[Any], *,
              model_settings: Optional[Dict[str, Any]] = None, temperature: Optional[float] = None,
              max_tokens: Optional[int] = None, stop: Any = None, enable_thinking: Optional[bool] = None,
              reasoning_effort: Optional[str] = None, tools: Optional[List[Any]] = None,
              request_context: Optional[Dict[str, Any]] = None, stream: bool = False) -> Any:
        """Run model inference (``core.model_inference``). Every option is a keyword; an unknown one is a TypeError."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.models.infer requires task context; use motet.do(model_inference, data=...) when outside a command")
        from motet.core.commands.builtin.model import model_inference
        from motet.core.commands.command_data_classes import ModelInferenceData
        ms = self._settings(provider, model_name, model_settings, temperature, max_tokens, stop, enable_thinking,
                            reasoning_effort)
        data = ModelInferenceData(messages=messages, model_settings=ms, tools=tools, request_context=request_context,
                                  stream=bool(stream))
        return self._motet.do(model_inference, data=data)

    def stream(self, provider: str, model_name: str, messages: List[Any], *,
               model_settings: Optional[Dict[str, Any]] = None, temperature: Optional[float] = None,
               max_tokens: Optional[int] = None, stop: Any = None, enable_thinking: Optional[bool] = None,
               reasoning_effort: Optional[str] = None, tools: Optional[List[Any]] = None,
               request_context: Optional[Dict[str, Any]] = None, stream_key: str = "") -> Any:
        """Run model streaming (``core.model_stream``); the options of ``infer``. ``stream_key`` is runtime code's
        (the command's own stream when empty); a bundle's call never carries one."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.models.stream requires task context; use motet.do(model_stream, data=...) when outside a command")
        from motet.core.commands.builtin.model import model_stream
        from motet.core.commands.command_data_classes import ModelStreamData
        ms = self._settings(provider, model_name, model_settings, temperature, max_tokens, stop, enable_thinking,
                            reasoning_effort)
        data = ModelStreamData(messages=messages, model_settings=ms, stream_key=stream_key or "", tools=tools,
                               request_context=request_context)
        return self._motet.do(model_stream, data=data)


# A run ``motet.workflows.start`` began: who may see and cancel it (runtime-written, a week).
WORKFLOW_START_KEY = "workflow_runs:started:{run_id}"
#: The run settings ``workflows.run`` and ``workflows.start`` take by keyword (``WorkflowExecutionData`` fields).
WORKFLOW_RUN_OPTIONS = ("workflow_name", "description", "max_parallel_steps", "enable_parallel_execution",
                        "retry_failed_steps", "max_step_retries", "handback_tools", "conversation_scope", "metadata")
WORKFLOW_START_TTL_SECONDS = 7 * 86400


def _finished_run(outcome: Any, *, meta_status: str) -> Dict[str, Any]:
    """``status`` plus ``result`` or ``error`` from a run's stored ``cmd:outcome`` envelope.

    ``completed`` carries the command's response: its data is the result, an
    error response is the error. ``error`` means the worker could not run
    the command at all. A failure reads ``cancelled`` when the run's meta
    says so (the run was cancelled), ``failed`` otherwise.
    """
    from pydantic import ValidationError

    from motet.core.commands.context.composition import _error_dict_from_envelope
    from motet.core.commands.response_models import parse_command_envelope

    failed = "cancelled" if meta_status == "cancelled" else "failed"
    if not isinstance(outcome, dict) or str(outcome.get("status") or "").lower() == "error":
        detail = outcome if isinstance(outcome, dict) else {}
        return {"status": failed, "error": {"type": str(detail.get("error_type") or "CommandFailed"),
                                            "message": str(detail.get("error") or "the run did not complete")}}
    try:
        response = parse_command_envelope(outcome.get("result"))
    except (ValidationError, TypeError, ValueError):
        return {"status": "completed", "result": outcome.get("result")}
    if response.status == "error":
        error = _error_dict_from_envelope(response.model_dump(mode="json"))
        return {"status": failed, "error": {k: error[k] for k in ("type", "message", "details")}}
    return {"status": "completed", "result": response.data}


class MotetWorkflowsHelper:
    """Facade over the workflow registry and the workflow_execution command.

    ``run`` waits for the result. ``start`` dispatches a run and returns its
    id at once, with a cancel scope of its own that every step inherits;
    ``status`` and ``cancel`` act on runs the caller started: the same
    principal and, for bundle code, the same bundle.
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def _rows_from_standard_worker(self) -> List[Dict[str, Any]]:
        """The tenant's workflows as ``core.workflow_list`` rows: a bundle worker loads no workflows itself."""
        from motet.core.commands.builtin.workflow import workflow_list
        from motet.core.commands.command_data_classes import WorkflowListData

        return list(self._motet.do(workflow_list, data=WorkflowListData(limit=None)).get("workflows") or [])

    def list(self) -> List[Any]:
        """List workflow ids the caller may run. Empty list means none exist.

        A bundle worker loads no workflows, so it asks a standard worker.
        """
        from motet.core.workflow.user_catalog import caller_of, list_visible_workflows

        if _on_bundle_worker() and getattr(self._motet, "task_id", None):
            return [str(row.get("workflow_id")) for row in self._rows_from_standard_worker() if row.get("workflow_id")]
        return [w.workflow_id for w in list_visible_workflows(caller_of(self._motet))]

    def get(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        """The workflow as a descriptor. None when it is absent or is an authored workflow the caller may not see."""
        from motet.core.commands.context.descriptors import workflow_descriptor
        from motet.core.workflow import WorkflowRegistry
        from motet.core.workflow.user_catalog import (
            caller_of,
            is_user_workflow_id,
            resolve_user_workflow_for_tenant,
            user_workflow_visible,
        )

        if _on_bundle_worker() and getattr(self._motet, "task_id", None):
            for row in self._rows_from_standard_worker():
                if row.get("workflow_id") == workflow_id:
                    return row
            return None
        try:
            if is_user_workflow_id(workflow_id):
                caller = caller_of(self._motet)
                workflow = resolve_user_workflow_for_tenant(workflow_id, caller.tenant_id)
                if workflow is not None and not user_workflow_visible(workflow, caller):
                    workflow = None
            else:
                workflow = WorkflowRegistry.get(workflow_id)
        except Exception as exc:
            if _is_lookup_miss(exc):
                return None
            raise
        return workflow_descriptor(workflow) if workflow is not None else None

    @staticmethod
    def _execution_data(workflow_id: str, context: Optional[Dict[str, Any]], scope: Dict[str, Any]) -> Any:
        """A ``WorkflowExecutionData`` for the run from a caller's ``locals()``: the ``WORKFLOW_RUN_OPTIONS`` that are set."""
        from motet.core.commands.command_data_classes import WorkflowExecutionData
        return WorkflowExecutionData(workflow_id=workflow_id, context=context or {},
                                     **child_options(**{name: scope[name] for name in WORKFLOW_RUN_OPTIONS}))

    def run(self, workflow_id: str, context: Optional[Dict[str, Any]] = None, *, workflow_name: Optional[str] = None,
            description: Optional[str] = None, max_parallel_steps: Optional[int] = None,
            enable_parallel_execution: Optional[bool] = None, retry_failed_steps: Optional[bool] = None,
            max_step_retries: Optional[int] = None, handback_tools: Optional[List[Dict[str, Any]]] = None,
            conversation_scope: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> Any:
        """Run a workflow and wait (``core.workflow_execution``). The options are its run settings; None keeps the default."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.workflows.run requires task context; use motet.do(workflow_execution, data=...) when outside a command")
        from motet.core.commands.builtin.workflow import workflow_execution
        data = self._execution_data(workflow_id, context, locals())
        return self._motet.do(workflow_execution, data=data)

    # --- runs in the background ---

    def _owner(self) -> Optional[str]:
        from motet.core.commands.context.state import running_bundle_id

        bundle = running_bundle_id(self._motet)
        return bundle if bundle and bundle != "core" else None

    def _start_key(self, run_id: str) -> str:
        from motet.core.distributed.tenant_keys import tenant_key

        tenant_id = normalize_tenant_id(getattr(self._motet, "tenant_id", ""))
        if not tenant_id:
            raise RuntimeError("motet.workflows needs the command's tenant")
        return tenant_key(tenant_id, WORKFLOW_START_KEY.format(run_id=run_id))

    def _redis(self) -> Any:
        redis = getattr(self._motet, "redis", None)
        if redis is None:
            raise RuntimeError("motet.workflows needs the worker's Redis client; this context has none")
        return redis

    def start(self, workflow_id: str, context: Optional[Dict[str, Any]] = None, *, workflow_name: Optional[str] = None,
              description: Optional[str] = None, max_parallel_steps: Optional[int] = None,
              enable_parallel_execution: Optional[bool] = None, retry_failed_steps: Optional[bool] = None,
              max_step_retries: Optional[int] = None, handback_tools: Optional[List[Dict[str, Any]]] = None,
              conversation_scope: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> str:
        """Start a workflow without waiting (the options of ``run``); returns the run id ``status`` and ``cancel`` take."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.workflows.start requires task context")
        import json
        import uuid

        from motet.core.commands.builtin.workflow import workflow_execution

        run_id = f"wfstart-{uuid.uuid4().hex}"
        data = self._execution_data(workflow_id, context, locals())
        instance = workflow_execution(
            task_id=self._motet.task_id,
            conversation_id=getattr(self._motet, "conversation_id", "") or "",
            tenant_id=getattr(self._motet, "tenant_id", "") or "",
            principal_id=getattr(self._motet, "principal_id", "") or "",
            project_id=getattr(self._motet, "project_id", "") or "",
            parent_command_id=getattr(self._motet, "command_id", None),
            # Its own scope, inherited by every step: cancel(run_id) stops this run and nothing else.
            cancel_scopes=[*list(getattr(self._motet, "cancel_scopes", None) or []), run_id],
            own_cancel_scope=run_id,
            data=data,
        )
        command_ids = self._motet.dispatch([instance])
        record = {
            "run_id": run_id, "workflow_id": workflow_id, "command_id": str(command_ids[0]) if command_ids else "",
            "principal_id": getattr(self._motet, "principal_id", "") or "", "bundle_id": self._owner() or "",
        }
        self._redis().set(self._start_key(run_id), json.dumps(record), ex=WORKFLOW_START_TTL_SECONDS)
        logger.info("workflow_started_in_background", run_id=run_id, workflow_id=workflow_id,
                    command_id=record["command_id"], bundle_id=record["bundle_id"] or None)
        return run_id

    def _started(self, run_id: str) -> Dict[str, Any]:
        """The record of a run the caller started; LookupError for any other run (absent or not the caller's)."""
        import json

        from motet.core.utils.redis_decode import redis_text

        raw = self._redis().get(self._start_key(str(run_id)))
        record = json.loads(redis_text(raw)) if raw else None
        caller = getattr(self._motet, "principal_id", "") or ""
        if (not isinstance(record, dict) or record.get("principal_id") != caller
                or (record.get("bundle_id") or None) != self._owner()):
            raise LookupError(f"workflow run {run_id!r} was not started by this caller")
        return record

    def status(self, run_id: str) -> Dict[str, Any]:
        """A started run: ``status`` (queued, executing, completed, failed, cancelled ...), and its result or error when done.

        The result or error is the run's stored outcome (``cmd:outcome``),
        which the worker writes for every command it finishes, waited on or
        not. No outcome yet answers the ``cmd:meta`` status alone; an
        outcome that is stored but does not open, or a store that cannot be
        read, raises.
        """
        from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager
        from motet.core.utils.redis_decode import normalize_redis_mapping
        from motet.core.distributed.tenant_keys import command_key

        record = self._started(run_id)
        command_id = record.get("command_id") or ""
        tenant_id = str(getattr(self._motet, "tenant_id", "") or "")
        meta = normalize_redis_mapping(self._redis().hgetall(command_key(tenant_id, "meta", command_id)) or {})
        answer: Dict[str, Any] = {"run_id": run_id, "workflow_id": record.get("workflow_id"),
                                  "status": str(meta.get("status") or "queued")}
        outcome = get_redis_command_data_manager().find_command_wait_outcome(
            command_id, tenant_id=tenant_id, project_id=getattr(self._motet, "project_id", None)) if command_id else None
        if outcome is not None:
            answer.update(_finished_run(outcome, meta_status=answer["status"]))
        return answer

    def cancel(self, run_id: str, *, reason: Optional[str] = None) -> Dict[str, Any]:
        """Cancel a run the caller started: every step of it stops at its next cancel check."""
        from motet.core.distributed.task_control import request_scope_cancel

        self._started(run_id)
        return request_scope_cancel(
            str(run_id), reason=reason or "cancelled by motet.workflows.cancel",
            principal_id=getattr(self._motet, "principal_id", None), source="motet.workflows",
            tenant_id=getattr(self._motet, "tenant_id", None),
        )


class MotetSchedulesHelper:
    """Facade over the schedule commands, which run on the platform worker.

    ``create``, ``list``, ``get``, ``suspend``, ``resume``, ``cancel`` and
    ``delete``. Bundle code's requests carry its bundle as ``owner_bundle``,
    so a bundle lists and changes only the schedules it created; ``run_as``
    acts as one of the bundle's service principals, as ``create`` does.
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def create(
        self,
        target_command_type: str,
        target_command_data: Dict[str, Any],
        schedule_type: str,
        *,
        run_as: Optional[str] = None,
        max_executions: Optional[int] = None,
        recurring_until: Optional[Any] = None,
        name: Optional[str] = None,
        scheduled_at: Optional[Any] = None,
        delay_seconds: Optional[int] = None,
        cron_expression: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        timezone: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        schedule_context: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Schedule a command (``core.schedule``, through motet.do()).

        ``max_executions`` stops a recurring schedule after that many runs and
        ``recurring_until`` (a datetime or ISO 8601 string) after that time;
        the other options are the schedule's ``ScheduleData`` fields
        (``cron_expression``, ``interval_seconds``, ``timezone``, ``scheduled_at``,
        ``delay_seconds``, ``name``, ``timeout_seconds``, ``priority``,
        ``max_retries``, ``schedule_context``); None keeps the default.

        The schedule runs as the caller. ``run_as`` names a service principal
        of the running bundle to run it as instead: one its manifest declares
        under ``run_as``, inside the bundle's own namespace. Any other
        principal raises CommandExecutionError (``RunAsNotAllowed``).
        """
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.schedules.create requires task context; use motet.do(ScheduleCommand, data=...) when outside a command")
        from motet.core.commands.builtin.schedule import ScheduleCommand
        from motet.core.commands.command_data_classes import ScheduleData
        principal_id = getattr(self._motet, "principal_id", "") or ""
        if run_as is not None:
            principal_id = self._authorized_run_as(run_as)
        options = child_options(
            max_executions=max_executions, recurring_until=recurring_until, name=name, scheduled_at=scheduled_at,
            delay_seconds=delay_seconds, cron_expression=cron_expression, interval_seconds=interval_seconds,
            timezone=timezone, timeout_seconds=timeout_seconds, priority=priority, max_retries=max_retries, schedule_context=schedule_context,
        )
        data = ScheduleData(target_command_type=target_command_type, target_command_data=target_command_data,
                            schedule_type=schedule_type, owner_bundle=self._owner(), **options)
        # Propagate identity so scheduled rows stamp the caller's tenant/principal
        # (otherwise DistributedCommand defaults tenant_id to "default" and
        # lifecycle tools reject cancel/suspend as cross-tenant).
        return self._motet.do(
            ScheduleCommand(
                task_id=self._motet.task_id,
                conversation_id=getattr(self._motet, "conversation_id", "") or "",
                tenant_id=getattr(self._motet, "tenant_id", "") or "",
                principal_id=principal_id,
                project_id=getattr(self._motet, "project_id", "") or "",
                data=data,
            )
        )

    def _authorized_run_as(self, run_as: str) -> str:
        """``run_as`` when the running bundle may act as it; raises otherwise."""
        from motet.core.bundles.run_as import check_run_as
        from motet.core.commands.context.state import running_bundle_id

        bundle_id = running_bundle_id(self._motet)
        problem = check_run_as(bundle_id, run_as)
        fields = {
            "bundle_id": bundle_id,
            "run_as": str(run_as),
            "caller_principal_id": getattr(self._motet, "principal_id", "") or "",
            "tenant_id": getattr(self._motet, "tenant_id", "") or "",
            "command_id": getattr(self._motet, "command_id", "") or "",
        }
        if problem:
            logger.warning("schedule_run_as_refused", reason=problem, **fields)
            raise CommandExecutionError(
                error_type="RunAsNotAllowed",
                message=problem,
                details={"bundle_id": bundle_id, "run_as": str(run_as)},
                recoverable=False,
                command_type="core.schedule",
                command_id=fields["command_id"],
            )
        logger.info("schedule_run_as_allowed", **fields)
        return str(run_as).strip()

    def _owner(self) -> Optional[str]:
        """The running bundle (None for runtime code): the owner its schedule requests carry."""
        from motet.core.commands.context.state import running_bundle_id

        bundle = running_bundle_id(self._motet)
        return bundle if bundle and bundle != "core" else None

    def _principal(self, run_as: Optional[str]) -> str:
        return self._authorized_run_as(run_as) if run_as is not None else (getattr(self._motet, "principal_id", "") or "")

    def _platform(self, command: Any, data: Any, run_as: Optional[str]) -> Any:
        """Run a schedule command on the platform worker as the caller (or its ``run_as`` principal)."""
        from motet.core.workers.worker_utils import PLATFORM_TARGET

        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.schedules requires task context")
        instance = command(
            task_id=self._motet.task_id,
            conversation_id=getattr(self._motet, "conversation_id", "") or "",
            tenant_id=getattr(self._motet, "tenant_id", "") or "",
            principal_id=self._principal(run_as),
            project_id=getattr(self._motet, "project_id", "") or "",
            data=data,
        )
        return self._motet.do(instance, target_worker_id=PLATFORM_TARGET)

    def list(self, *, run_as: Optional[str] = None, status: Optional[str] = None) -> List[Any]:
        """The caller's schedules (its tenant and project; its own principal's; its bundle's when bundle code asks), as dicts.

        The platform worker holds the schedules: this asks it
        (``core.schedule_list``). ``run_as`` lists a service principal's.
        """
        from motet.core.commands.builtin.schedule import schedule_list
        from motet.core.commands.command_data_classes import ScheduleListData

        listing = self._platform(schedule_list, ScheduleListData(limit=200, status=status, owner_bundle=self._owner()),
                                 run_as)
        return list((listing or {}).get("schedules") or [])

    def get(self, schedule_id: str, *, run_as: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """One of the caller's schedules as a dict; None when it is absent or not the caller's."""
        from motet.core.commands.builtin.schedule import schedule_list
        from motet.core.commands.command_data_classes import ScheduleListData

        listing = self._platform(
            schedule_list, ScheduleListData(schedule_id=schedule_id, owner_bundle=self._owner()), run_as)
        found = list((listing or {}).get("schedules") or [])
        return found[0] if found else None

    def _change(self, schedule_id: str, action: str, run_as: Optional[str]) -> Dict[str, Any]:
        from motet.core.commands.builtin.schedule import schedule_change
        from motet.core.commands.command_data_classes import ScheduleChangeData

        return self._platform(
            schedule_change, ScheduleChangeData(schedule_id=schedule_id, action=action, owner_bundle=self._owner()),
            run_as)

    def suspend(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        """Pause an active schedule; raises when it is not the caller's or not active."""
        return self._change(schedule_id, "suspend", run_as)

    def resume(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        """Resume a paused schedule; raises when it is not the caller's or not paused."""
        return self._change(schedule_id, "resume", run_as)

    def cancel(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        """Stop a schedule for good, keeping its record; raises when it is not the caller's."""
        return self._change(schedule_id, "cancel", run_as)

    def delete(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        """Remove a schedule and its record; raises when it is not the caller's."""
        return self._change(schedule_id, "delete", run_as)


class MotetEventsHelper:
    """``motet.events``: publish on the event bus as this command.

    ``publish`` is ``motet.publish_event``, so a resumable body that is
    replaying does not publish again. Events are received with
    ``motet.observe_events``.
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def publish(self, event: Dict[str, Any]) -> None:
        """Publish ``event`` on this command's tenant channel; ``PermissionError`` when it names another tenant."""
        self._motet.publish_event(event)


class CommandHandle:
    """A command by its registered name: what ``motet.commands.get`` returns.

    ``do`` / ``join`` / ``apply`` / ``maybe`` / ``dispatch`` accept a handle
    where they accept a command function, with the data as a dict. The
    worker that runs the command validates the data against ``schema``.
    """

    __slots__ = ("name", "description", "schema", "timeout_seconds", "bundle_id", "__command_type__")

    def __init__(
        self,
        name: str,
        *,
        description: str = "",
        schema: Optional[Dict[str, Any]] = None,
        timeout_seconds: Optional[int] = None,
        bundle_id: Optional[str] = None,
    ) -> None:
        self.name = name
        self.description = description
        self.schema = dict(schema or {})
        self.timeout_seconds = timeout_seconds
        self.bundle_id = bundle_id
        # How composition finds the command's registration.
        self.__command_type__ = name

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "schema": dict(self.schema),
            "timeout_seconds": self.timeout_seconds,
            "bundle_id": self.bundle_id,
        }

    def __repr__(self) -> str:
        return f"CommandHandle({self.name!r})"


class MotetCommandsHelper:
    """
    ADR-0084: Facade for command discovery and run-by-type (dynamic dispatch).

    Use when you have a command type string (e.g. from API or workflow config) and want to
    list available commands or execute by type without importing each command.
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def list(self, bundle_id: Optional[str] = None) -> List[str]:
        """List registered command type identifiers (optionally filtered by bundle_id)."""
        from motet.core.commands.command_type_registry import command_type_registry
        return command_type_registry.get_command_types(bundle_id=bundle_id)

    @staticmethod
    def _registration(command_type: str) -> Optional[Any]:
        """The registration for a qualified or bare name; on a bundle worker, another bundle's by proxy."""
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.commands.distributed import DistributedCommand

        DistributedCommand._ensure_commands_registered()
        # Accept bare name (e.g. "tool_execution") or qualified ("core.tool_execution")
        name = str(command_type or "")
        for key in (name, name if name.startswith("core.") else "core." + name):
            reg = command_type_registry.get(key)
            if reg is not None:
                return reg
        # A bundle worker learns of a bundle published after it loaded its own.
        from motet.core.bundles.tenant_proxies import refresh_for_missing

        if refresh_for_missing(name):
            return command_type_registry.get(name)
        return None

    def get(self, command_type: str) -> Optional[CommandHandle]:
        """The command registered under ``command_type`` as a handle; None when there is none."""
        reg = self._registration(command_type)
        if reg is None:
            return None
        metadata = getattr(reg, "metadata", None) or {}
        schema: Dict[str, Any] = {}
        data_class = getattr(reg, "data_class", None)
        if data_class is not None and hasattr(data_class, "model_json_schema"):
            try:
                schema = data_class.model_json_schema()
            except Exception as exc:
                logger.warning(
                    "command_handle_schema_failed",
                    command_type=reg.command_type,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
        return CommandHandle(
            reg.command_type,
            description=str(getattr(reg, "description", "") or ""),
            schema=schema,
            timeout_seconds=metadata.get("timeout_seconds"),
            bundle_id=getattr(reg, "bundle_id", None),
        )

    def run(self, command_type: str, data: Any, *, timeout_seconds: Optional[int] = None, priority: Optional[int] = None,
            max_retries: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> Any:
        """Execute a command by type: ``motet.do(handle, data=...)`` with the child's options. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError("motet.commands.run requires task context; use motet.do(cmd, data=...) when outside a command")
        handle = self.get(command_type)
        if handle is None:
            available = self.list()
            raise ValueError(f"Unknown command type: {command_type}. Available: {available[:20]}{'...' if len(available) > 20 else ''}")
        return self._motet.do(handle, data=data, **child_options(timeout_seconds=timeout_seconds, priority=priority,
                                                                 max_retries=max_retries, metadata=metadata))


class MotetConversationsHelper:
    """
    ADR-0084: Facade over conversation commands (list/get/clear/register/rename/search).

    Delegates to conversations_list, conversation_get, conversation_clear,
    conversation_register, conversation_rename, conversation_search when task context exists.
    list() and search() use an inner path when no task_id (list_conversations_sync; the memory
    manager after the permission check); get/clear/register/rename require task context and raise
    if absent.
    """

    __slots__ = ("_motet",)

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    def _require_identity(self) -> tuple[str, str, str]:
        """Require non-empty project/tenant/principal identity in MotetContext."""
        project_id, tenant_id, principal_id = require_context_identity(
            self._motet,
            operation="motet.conversations.list",
        )
        return project_id, tenant_id, principal_id

    def list(
        self,
        limit: int = 100,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List conversations. Delegates to conversations_list when task_id set; else uses list_conversations_sync."""
        if getattr(self._motet, "task_id", None):
            from motet.core.commands.builtin.conversation import conversations_list
            from motet.core.commands.command_data_classes import ListConversationsData
            result = self._motet.do(
                conversations_list,
                data=ListConversationsData.model_validate(
                    {
                        "limit": limit,
                        "agent_id": agent_id,
                        "surface_id": surface_id,
                    }
                ),
            )
            return result.get("conversations", [])
        from motet.core.agents import resolve_agent_id
        from motet.core.conversations.registry import list_conversations_sync
        project_id, tenant_id, principal_id = self._require_identity()
        effective_agent_id = resolve_agent_id(agent_id)
        convs = list_conversations_sync(
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            limit=limit,
            agent_id=effective_agent_id,
            surface_id=surface_id,
        )
        return convs

    def get(self, conversation_id: str, cursor: Optional[str] = None, page_size: int = 50) -> Dict[str, Any]:
        """A page of one conversation (history, next_cursor, counts). Delegates to conversation_get. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.get requires task context; use motet.do(conversation_get, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_get
        from motet.core.commands.command_data_classes import GetConversationData
        return self._motet.do(conversation_get, data=GetConversationData(conversation_id=conversation_id, cursor=cursor,
                                                                          page_size=page_size))

    def clear(self, conversation_id: str) -> Dict[str, Any]:
        """Clear a conversation and isolated descendants (registry + memory/vector). Delegates to conversation_clear. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.clear requires task context; use motet.do(conversation_clear, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_clear
        from motet.core.commands.command_data_classes import ClearConversationData
        return self._motet.do(conversation_clear, data=ClearConversationData(conversation_id=conversation_id))

    def register(
        self,
        conversation_id: str,
        title: Optional[str] = None,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Register or touch a conversation. Delegates to conversation_register. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.register requires task context; use motet.do(conversation_register, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_register
        from motet.core.commands.command_data_classes import RegisterConversationData
        return self._motet.do(
            conversation_register,
            data=RegisterConversationData(
                conversation_id=conversation_id,
                title=title,
                agent_id=agent_id,
                surface_id=surface_id,
            ),
        )

    def rename(self, conversation_id: str, title: str) -> Dict[str, Any]:
        """Rename a conversation. Delegates to conversation_rename. Requires task context."""
        if not getattr(self._motet, "task_id", None):
            raise RuntimeError(
                "motet.conversations.rename requires task context; use motet.do(conversation_rename, data=...) when outside a command"
            )
        from motet.core.commands.builtin.conversation import conversation_rename
        from motet.core.commands.command_data_classes import UpdateConversationTitleData
        return self._motet.do(
            conversation_rename,
            data=UpdateConversationTitleData(conversation_id=conversation_id, title=title),
        )

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        since: Optional[Any] = None,
        until: Optional[Any] = None,
        include_current: bool = False,
        include_older: bool = False,
    ) -> ConversationSearchResult:
        """Passages from the person's own conversations in this project (``core.conversation_search``).

        ``since`` / ``until`` (a datetime or ISO 8601 string, UTC when naive)
        bound when it was said; without them, date words in ``query`` do.
        The conversation the call comes from is left out unless
        ``include_current``; ``include_older`` also runs the detailed search
        over the person's shelved conversations. Returns a
        ``ConversationSearchResult`` (matches best first, the window
        applied, whether the detailed search ran), mapped by
        ``public_conversation_search`` on both paths. Bundle code needs
        ``conversations: read``. With
        task context it is a ``core.conversation_search`` call; otherwise
        the memory manager searches.
        """
        from motet.core.commands.command_data_classes import ConversationSearchData

        data = ConversationSearchData(query=query, limit=limit, since=since, until=until,
                                      include_current=include_current, include_older=include_older)
        if getattr(self._motet, "task_id", None):
            from motet.core.commands.builtin.memory import conversation_search

            return public_conversation_search(self._motet.do(conversation_search, data=data))
        from motet.core.bundles.permissions import require

        require(self._motet, "conversations", level="read")
        manager = (getattr(self._motet, "_worker_context", None) or {}).get("memory_manager")
        if manager is None:
            raise ValueError("Memory manager not available")
        exclude = None if include_current else (getattr(self._motet, "conversation_id", None) or None)
        return public_conversation_search(manager.search_conversations(
            data.query, limit=data.limit, since=data.since, until=data.until, exclude_conversation=exclude,
            motet_context=self._motet, include_older=data.include_older,
        ))


class MotetLockboxHelper:
    """``motet.lockbox`` for a tools bundle's code: the Lockbox entries of the person the command runs as.

    Served on the bundle's own seat. ``answer`` asks the API with the seat's
    lease and the running command's user grant (``HttpVaultClient.entry_use``):
    the API names the bundle from the lease, checks the installed version's
    manifest and hosts and the person's use record, and records the use.
    ``use`` is the SDK's call: the entry, or ``LockboxEntryUnavailable``.
    Runtime code does not use this helper: it reads an entry through
    ``motet.core.security.lockbox.Lockbox`` as the consumer it is.
    """

    def __init__(self, motet: Any, client: Any) -> None:
        self._motet = motet
        self._client = client

    def answer(self, entry: str) -> Dict[str, Any]:
        """The API's answer for ``entry``: its ``state``, the ``value`` when connected, and what a card names.

        Raises ``PermissionError`` when no bundle's code is running, off a
        bundle seat, or when the API refuses the bundle the entry.
        """
        from motet.core.commands.context.state import running_bundle_id

        name = str(entry or "").strip()
        if not name:
            raise ValueError("motet.lockbox.use() takes the entry's id, such as \"github\"")
        if not running_bundle_id(self._motet):
            raise PermissionError(
                "motet.lockbox.use() is for a tools bundle's code; runtime code reads a person's entry through "
                "the Lockbox as its own consumer")
        ask = getattr(self._client, "entry_use", None)
        if ask is None:
            raise PermissionError("a person's Lockbox entry is given to a bundle's code on its bundle seat only")
        return dict(ask(name, self._motet))

    def use(self, entry: str) -> Any:
        """The calling person's entry (``motet_sdk.LockboxEntry``); ``LockboxEntryUnavailable`` when it cannot be used."""
        from motet_sdk.lockbox import entry_from_answer

        return entry_from_answer(str(entry or "").strip(), self.answer(entry))


class MotetVaultHelper:
    """
    Vault helper bound to the current MotetContext.

    Forwards to the process-wide vault client with this command's identity.
    Callers cannot supply a different principal or tenant.
    """

    __slots__ = ("_motet", "_client")

    def __init__(self, motet: "MotetContext", client: Any) -> None:
        self._motet = motet
        self._client = client

    def _require(self, name: str) -> None:
        from motet.core.bundles.permissions import require

        require(self._motet, "credentials", name=name)

    def _bound_context(self) -> Any:
        require_context_identity(self._motet, operation="motet.vault")
        return self._motet

    def _refuse_platform_row(self, method: str, name: str) -> None:
        """Command and bundle code always carries a tenant: platform and KEK rows are not its to read or change.

        Nor is a person's own entry (their sign-in, a token in their
        Lockbox): the lockbox is its one reader, for an MCP server that
        person allowed. Raised here, before any vault call.
        """
        from motet_sdk.vault_ids import is_person_entry_credential, vault_credential_id, vault_platform_refusal

        reason = vault_platform_refusal(method, name)
        if reason:
            from motet.core.commands.context.state import running_bundle_id

            logger.warning(
                "vault_person_entry_refused" if is_person_entry_credential(vault_credential_id(method, name))
                else "vault_platform_credential_refused",
                credential_key=vault_credential_id(method, name),
                method=method,
                bundle_id=running_bundle_id(self._motet),
                tenant_id=getattr(self._motet, "tenant_id", None),
            )
            raise PermissionError(reason)

    def _audited(self, credential_key: str, method: str, value: Any) -> Any:
        """``value``, after recording the read on the audit stream when bundle code made it."""
        from motet.core.commands.context.state import running_bundle_id

        if running_bundle_id(self._motet) not in (None, "", "core"):  # runtime code reads unrecorded
            from motet.core.audit.events import record_credential_read

            record_credential_read(self._motet, credential_key=credential_key, found=value is not None, method=method)
        return value

    # --- a bundle's own space ---

    def _own_bundle(self) -> Optional[str]:
        """The bundle whose code is running (its space is the one get/store/delete reach), or None for runtime code."""
        from motet.core.commands.context.state import running_bundle_id

        bundle = running_bundle_id(self._motet)
        return bundle if bundle and bundle != "core" else None

    def _space_id(self, bundle: str, method: str, name: str, scope: Any) -> tuple:
        """(vault id, scope) for ``name`` in ``bundle``'s space; ``scope`` is ``"tenant"`` (None) or ``"user"``."""
        from motet_sdk.bundle_credentials import SCOPE_TENANT, bundle_credential_id

        chosen = str(scope or SCOPE_TENANT)
        try:
            credential_id = bundle_credential_id(bundle, name, scope=chosen,
                                                 principal_id=str(getattr(self._motet, "principal_id", "") or ""))
        except ValueError as exc:
            raise ValueError(f"motet.vault.{method}(): {exc}") from exc
        return credential_id, chosen

    @staticmethod
    def _no_scope_outside_a_bundle(method: str, scope: Any) -> None:
        if scope is not None:
            raise ValueError(f"motet.vault.{method}(): scope names a value in a bundle's own space; "
                             "the code running here is not a bundle's")

    def _refuse_bundle_space(self, method: str, credential_id: str) -> None:
        """Code outside a bundle, and every shared read, is refused a ``bundle:`` id: a bundle's values are its own."""
        from motet_sdk.bundle_credentials import bundle_space_refusal

        reason = bundle_space_refusal(method, credential_id)
        if reason:
            logger.warning("vault_bundle_space_refused", credential_key=credential_id, method=method,
                           bundle_id=self._own_bundle(), tenant_id=getattr(self._motet, "tenant_id", None))
            raise PermissionError(reason)

    def _require_secret(self, bundle: str, name: str, credential_id: str, value: Any) -> None:
        """Raise ``BundleSecretMissing`` when ``name`` is a required secret of ``bundle`` and the read found nothing."""
        if value is not None:
            return
        from motet.core.bundles.credential_space import is_required_secret

        if is_required_secret(bundle, name):
            from motet_sdk.bundle_credentials import BundleSecretMissing

            logger.warning("bundle_secret_missing", bundle_id=bundle, secret=name, credential_key=credential_id,
                           tenant_id=getattr(self._motet, "tenant_id", None))
            raise BundleSecretMissing(bundle, name)

    @staticmethod
    def _read_options(credential_type: Any, required_scopes: Any) -> Dict[str, Any]:
        """A read's options for the vault client: the type and scopes as their enums (a string names one)."""
        from motet.core.security.vault_service import CredentialScope, CredentialType

        options: Dict[str, Any] = {}
        if credential_type is not None:
            options["credential_type"] = CredentialType(credential_type)
        if required_scopes is not None:
            options["required_scopes"] = [CredentialScope(scope) for scope in required_scopes]
        return options

    def get_credential(
        self, credential_key: str, *, scope: Optional[str] = None, credential_type: Any = None,
        required_scopes: Optional[List[Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """The credential dict, or None when absent.

        In a bundle's code ``credential_key`` is a short name in the bundle's
        own space (``scope="tenant"``, the default, or ``"user"``); a required
        secret the manifest declares raises ``BundleSecretMissing`` when it is
        not set. Code outside a bundle reads the tenant's namespace and is
        refused ``bundle:`` ids, platform rows and tenant keys.
        ``credential_type`` (a ``CredentialType`` or its value) checks the
        row's type; ``required_scopes`` the scopes the read needs.
        """
        options = self._read_options(credential_type, required_scopes)
        bundle = self._own_bundle()
        if bundle is None:
            self._no_scope_outside_a_bundle("get_credential", scope)
            self._refuse_bundle_space("get_credential", credential_key)
            self._refuse_platform_row("get_credential", credential_key)
            return self._client.get_credential(credential_key, self._bound_context(), **options)
        credential_id, chosen = self._space_id(bundle, "get_credential", credential_key, scope)
        value = self._audited(credential_id, "get_credential",
                              self._client.get_credential(credential_id, self._bound_context(), **options))
        if chosen == "tenant":
            self._require_secret(bundle, credential_key, credential_id, value)
        return value

    def store_credential(
        self,
        credential_key: str,
        credential_data: Dict[str, Any],
        *,
        scope: Any = None,
        credential_type: Any = None,
    ) -> bool:
        """Store a credential.

        In a bundle's code, ``credential_key`` is a short name in the
        bundle's own space: ``scope="tenant"`` (the default) is one value
        for the tenant, ``scope="user"`` one for this command's principal.
        Code outside a bundle stores in the tenant's namespace for this
        command's principal (``scope`` is then a ``CredentialScope``; never a
        ``bundle:``, platform or KEK id). ``credential_type`` (``custom`` by
        default) is the row's type, as its enum or its value.
        """
        from motet.core.security.vault_service import CredentialScope, CredentialType

        options: Dict[str, Any] = {}
        if credential_type is not None:
            options["credential_type"] = CredentialType(credential_type)
        bundle = self._own_bundle()
        if bundle is None:
            self._refuse_bundle_space("store_credential", credential_key)
            self._refuse_platform_row("store_credential", credential_key)
            if scope is not None:
                return self._client.store_credential(credential_key, credential_data, self._bound_context(),
                                                     scope=scope, **options)
            return self._client.store_credential(credential_key, credential_data, self._bound_context(), **options)
        credential_id, chosen = self._space_id(bundle, "store_credential", credential_key, scope)
        vault_scope = CredentialScope.PRINCIPAL if chosen == "user" else CredentialScope.TENANT
        return self._client.store_credential(credential_id, credential_data, self._bound_context(),
                                             scope=vault_scope, **options)

    def delete_credential(self, credential_key: str, *, scope: Optional[str] = None) -> bool:
        """Delete a credential: in a bundle's code from its own space (``scope`` as for a store)."""
        bundle = self._own_bundle()
        if bundle is None:
            self._no_scope_outside_a_bundle("delete_credential", scope)
            self._refuse_bundle_space("delete_credential", credential_key)
            self._refuse_platform_row("delete_credential", credential_key)
            return self._client.delete_credential(credential_key, self._bound_context())
        credential_id, _ = self._space_id(bundle, "delete_credential", credential_key, scope)
        return self._client.delete_credential(credential_id, self._bound_context())

    # --- the tenant's shared credentials: read-only, declared ---

    def get_shared_credential(self, name: str, *, credential_type: Any = None,
                              required_scopes: Optional[List[Any]] = None) -> Optional[Dict[str, Any]]:
        """A shared tenant credential (read-only) the bundle's ``permissions.credentials`` names, or None."""
        options = self._read_options(credential_type, required_scopes)
        self._refuse_bundle_space("get_shared_credential", name)
        self._refuse_platform_row("get_shared_credential", name)
        self._require(name)
        return self._audited(name, "get_shared_credential",
                             self._client.get_credential(name, self._bound_context(), **options))

    def _refuse_shared(self, method: str, service_name: str) -> None:
        from motet_sdk.vault_ids import vault_credential_id

        self._refuse_bundle_space(method, vault_credential_id(method, service_name))
        self._refuse_platform_row(method, service_name)

    def get_api_key(self, service_name: str) -> Optional[str]:
        """Return the API key string for a provider, or None when absent (never a platform provider's)."""
        self._refuse_shared("get_api_key", service_name)
        self._require(service_name)
        return self._audited(service_name, "get_api_key",
                             self._client.get_api_key(service_name, self._bound_context()))

    def get_bearer_token(self, service_name: str) -> Optional[str]:
        """Return a bearer token for a service, or None when absent."""
        self._refuse_shared("get_bearer_token", service_name)
        self._require(service_name)
        return self._audited(service_name, "get_bearer_token",
                             self._client.get_bearer_token(service_name, self._bound_context()))

