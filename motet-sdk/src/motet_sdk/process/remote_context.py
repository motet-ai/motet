"""
Motet SDK - RemoteMotetContext: the MotetContext a bundle's code gets in its process.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Every helper is an upcall over the session (``motet_sdk.process.host``),
    served by the seat's runtime with the command's real ``MotetContext`` and
    its permission policy. The surface is the SDK's ``MotetContext`` Protocol
    (``motet_sdk.context``): identity, ``state``, ``memory``, ``tools``,
    ``agents``, ``models``, ``workflows``, ``schedules``, ``commands``,
    ``conversations``, ``vault``, ``events``, ``artifact_store``, streaming,
    ``observe_events``, ``add_warning``, ``last_metadata``, ``replaying`` and
    the composition helpers ``do`` / ``join`` / ``apply`` / ``maybe`` /
    ``dispatch``. Commands travel by registered name: a function decorated with
    ``@motet.command`` carries its name (``__command_type__``), a
    ``CommandHandle`` from ``commands.get`` carries its own, and a string is a
    name. ``memory`` and ``conversations.search`` return the public models of
    ``motet_sdk.models`` (``Fact``, ``StoreResult``, ``ForgetResult``,
    ``ConversationSearchResult``), parsed from the upcall's result; a member
    outside them fails the parse.

    Every helper names its options (``options`` keeps the ones a call set
    for the upcall's ``kwargs``; the interface description lists the same
    names per method), so an unknown keyword is a TypeError before the
    wire and the runtime refuses one the description does not list.

    Errors keep their types: a failed command raises ``CommandExecutionError``
    (``GatherExecutionError`` for ``join``, ``ApplyExecutionError`` for
    ``apply``), a refused permission ``BundlePermissionRefused``, a helper's own
    error the builtin it raised (see ``motet_sdk.process.errors``).

    ``observe_events`` is a streamed reply: the runtime filters by event type
    and pushes each event; ``custom_filter`` and the callback run here, on the
    observation's own thread. A subscription ends when its block ends, and the
    runtime closes any the call left open when the call ends.

    ``publish_event`` applies the event tenant and namespace rules
    (``motet_sdk.events``) before the notification leaves: an event naming
    another tenant, or a kind outside the bundle's ``{bundle}.*`` namespace,
    raises ``PermissionError`` here, as it does in the runtime, and the
    runtime's servicer applies the same rules again and stamps the event's id
    and provenance.

    ``stream_event`` / ``stream_token`` / ``ensure_stream`` apply the stream
    rules (``motet_sdk.streams``) the same way: one of Motet's frame names
    (``end``, ``suspended``, ``reasoning_step``, ...) or another task's
    response stream raises ``PermissionError`` here, and ``ensure_stream``'s
    TTL is held to a minute through a day.

    ``tool_output(text, stream="stdout")`` is a running tool's live output
    for the client: held per stream and sent about every quarter second as
    ``tool_output.send``, within the budget the workspace shells use
    (``motet_sdk.streams.ToolOutputBudget``); ``flush_tool_output`` sends
    what is held when the call's body ends.

    Usage:
        The host builds one per call; bundle code receives it as the ``motet``
        parameter or through ``get_motet_context()``.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Set, Tuple, Union

from motet_sdk.events import event_for_tenant, namespaced_kind
from motet_sdk.lockbox import LockboxEntry, entry_from_answer
from motet_sdk.models import (
    ArtifactMetadata,
    CommandMetadata,
    ConversationSearchResult,
    Fact,
    ForgetResult,
    StoreResult,
)
from motet_sdk.process import wire
from motet_sdk.process.errors import CallCancelled, exception_for_error
from motet_sdk.streams import (
    TOOL_OUTPUT_INTERVAL_S,
    TOOL_OUTPUT_STREAMS,
    ToolOutputBudget,
    bundle_stream_ttl,
    check_stream_write,
    keep_tail,
)


class Session(Protocol):
    """What the remote context needs from the host: one upcall, one streamed upcall, one notification."""

    def upcall(self, call: str, method: str, params: Dict[str, Any]) -> Any: ...

    def upcall_stream(
        self, call: str, method: str, params: Dict[str, Any], on_part: Callable[[Any, bool], None]
    ) -> Any: ...

    def notify(self, call: str, method: str, params: Dict[str, Any]) -> None: ...


def _jsonable(value: Any) -> Any:
    """``value`` as the JSON (plus bytes) the wire carries: models dumped, sets sorted."""
    if value is None or isinstance(value, (str, int, float, bool, bytes)):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(v) for v in value)
    if hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict

        return _jsonable(asdict(value))
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def command_name(target: Any) -> str:
    """The registered name of a composition target: a name, a decorated function or a handle."""
    if isinstance(target, str) and target:
        return target
    name = getattr(target, "__command_type__", None)
    if isinstance(name, str) and name:
        return name
    if isinstance(getattr(target, "name", None), str) and hasattr(target, "schema"):
        return str(target.name)
    raise TypeError(
        "a command is its registered name, a function decorated with @motet.command, or a handle from "
        f"motet.commands.get; got {type(target).__name__}"
    )


def options(**named: Any) -> Dict[str, Any]:
    """The options a call set, for the upcall's ``kwargs``: every named keyword whose value is not None.

    Each helper names its options (the interface description lists the same
    names), so an unknown keyword is a TypeError here, before the wire, and
    the runtime refuses one the description does not list.
    """
    return _jsonable({name: value for name, value in named.items() if value is not None})


def _data(value: Any) -> Any:
    return {} if value is None else _jsonable(value)


class RemoteEvent(dict):
    """An event pushed to an observation: a dict (``kind``, ``data``, ...) that also reads as attributes."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    @property
    def kind(self) -> str:
        return str(self.get("kind") or self.get("event_type") or "")


@dataclass
class RemoteToolInfo:
    """A tool as ``tools.get`` / ``tools.list`` report it (the SDK's ``ToolInfo``)."""

    name: str
    description: str = ""
    category: str = "general"
    keywords: List[str] = field(default_factory=list)
    priority: int = 0
    schema: Dict[str, Any] = field(default_factory=dict)
    presentation: Dict[str, Any] = field(default_factory=dict)
    timeout_seconds: Optional[float] = None
    bundle_id: Optional[str] = None

    @property
    def json_schema(self) -> Dict[str, Any]:
        return dict(self.schema)

    @classmethod
    def from_descriptor(cls, row: Dict[str, Any]) -> "RemoteToolInfo":
        name = str(row.get("name") or "")
        return cls(
            name=name,
            description=str(row.get("description") or ""),
            category=str(row.get("category") or "general"),
            keywords=[str(k) for k in (row.get("keywords") or [])],
            priority=int(row.get("priority") or 0),
            schema=dict(row.get("schema") or row.get("json_schema") or {}),
            presentation=dict(row.get("presentation") or {}),
            timeout_seconds=row.get("timeout_seconds"),
            bundle_id=row.get("bundle_id") or None,
        )


class RemoteCommandHandle:
    """A command by its registered name: what ``commands.get`` returns (the SDK's ``CommandHandle``)."""

    __slots__ = ("name", "description", "schema", "timeout_seconds", "bundle_id", "__command_type__")

    def __init__(self, row: Dict[str, Any]) -> None:
        self.name = str(row.get("name") or "")
        self.description = str(row.get("description") or "")
        self.schema = dict(row.get("schema") or {})
        self.timeout_seconds = row.get("timeout_seconds")
        self.bundle_id = row.get("bundle_id")
        self.__command_type__ = self.name

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "description": self.description, "schema": dict(self.schema),
                "timeout_seconds": self.timeout_seconds, "bundle_id": self.bundle_id}

    def __repr__(self) -> str:
        return f"CommandHandle({self.name!r})"


class _Helper:
    __slots__ = ("_motet",)

    def __init__(self, motet: "RemoteMotetContext") -> None:
        self._motet = motet

    def _up(self, method: str, **params: Any) -> Any:
        return self._motet._upcall(method, params)

    def _notify(self, method: str, **params: Any) -> None:
        self._motet._notify(method, params)


class RemoteStateHelper(_Helper):
    """``motet.state`` over the session."""

    def get(self, key: str, scope: str = "project") -> Any:
        return self._up("state.get", key=key, scope=scope)["value"]

    def set(self, key: str, value: Any, ttl_seconds: Optional[int] = None, scope: str = "project",
            if_absent: bool = False) -> bool:
        return bool(self._up("state.set", key=key, value=_jsonable(value), ttl_seconds=ttl_seconds, scope=scope,
                             if_absent=bool(if_absent))["stored"])

    def delete(self, key: str, scope: str = "project") -> bool:
        return bool(self._up("state.delete", key=key, scope=scope)["deleted"])

    def keys(self, prefix: str = "", scope: str = "project") -> List[str]:
        return list(self._up("state.keys", prefix=prefix, scope=scope)["keys"])


class RemoteMemoryHelper(_Helper):
    """``motet.memory`` over the session: the person's facts, as the SDK's public models."""

    def store(self, text: str, *, kind: Optional[str] = None, subject: Optional[str] = None,
              source: Optional[str] = None, entities: Optional[List[str]] = None,
              confidence: Optional[float] = None, pinned: Optional[bool] = None,
              evidence_span: Optional[str] = None, scope: str = "person",
              safety_critical: Optional[bool] = None) -> StoreResult:
        fields = {"kind": kind, "subject": subject, "source": source, "entities": entities, "confidence": confidence,
                  "pinned": pinned, "safety_critical": safety_critical, "evidence_span": evidence_span,
                  "scope": scope if scope != "person" else None}
        row = self._up("memory.store", text=text, **{k: v for k, v in fields.items() if v is not None})["result"]
        return StoreResult.model_validate(row)

    def recall(self, query: str = "", limit: int = 10, *, include_superseded: bool = False) -> List[Fact]:
        rows = self._up("memory.recall", query=query, limit=limit, include_superseded=bool(include_superseded))["facts"]
        return [Fact.model_validate(row) for row in rows]

    def forget(self, memory_ids: Optional[List[str]] = None, *, description: Optional[str] = None,
               subject: Optional[str] = None, scope: str = "person") -> ForgetResult:
        fields = {"memory_ids": memory_ids, "description": description, "subject": subject,
                  "scope": scope if scope != "person" else None}
        row = self._up("memory.forget", **{k: v for k, v in fields.items() if v is not None})["result"]
        return ForgetResult.model_validate(row)


class RemoteToolsHelper(_Helper):
    """``motet.tools`` over the session."""

    def get(self, name: str) -> Optional[RemoteToolInfo]:
        row = self._up("tools.get", name=name)["tool"]
        return RemoteToolInfo.from_descriptor(row) if row else None

    def list(self) -> Dict[str, RemoteToolInfo]:
        rows = self._up("tools.list")["tools"]
        infos = [RemoteToolInfo.from_descriptor(r) for r in rows]
        return {info.name: info for info in infos}

    def describe(self, name: str) -> Optional[Dict[str, Any]]:
        return self._up("tools.describe", name=name)["tool"]

    def execute(self, name: str, params: Dict[str, Any], *, allow: Optional[set] = None, deny: Optional[set] = None,
                timeout: Optional[float] = None, role: Optional[str] = None) -> Dict[str, Any]:
        return dict(self._up(
            "tools.execute", name=name, params=_jsonable(params or {}),
            allow=sorted(allow) if allow is not None else None, deny=sorted(deny) if deny is not None else None,
            timeout=timeout, role=role,
        )["result"])


class RemoteAgentsHelper(_Helper):
    """``motet.agents`` over the session."""

    def list(self, principal_roles: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        return list(self._up("agents.list", principal_roles=principal_roles)["agents"])

    def get(self, agent_id: str) -> Optional[Dict[str, Any]]:
        return self._up("agents.get", agent_id=agent_id)["agent"]

    def turn(self, agent_id: str, messages: List[Any], *, context: Optional[Dict[str, Any]] = None,
             overrides: Optional[Dict[str, Any]] = None) -> Any:
        return self._up("agents.turn", agent_id=agent_id, messages=_jsonable(messages),
                        kwargs=options(context=context, overrides=overrides))["result"]


class RemoteModelsHelper(_Helper):
    """``motet.models`` over the session."""

    def list(self, provider: Optional[str] = None) -> List[Dict[str, Any]]:
        return list(self._up("models.list", provider=provider)["models"])

    def get(self, provider: str, name: str) -> Optional[Dict[str, Any]]:
        return self._up("models.get", provider=provider, name=name)["model"]

    def infer(self, provider: str, model_name: str, messages: List[Any], *,
              model_settings: Optional[Dict[str, Any]] = None, temperature: Optional[float] = None,
              max_tokens: Optional[int] = None, stop: Any = None, enable_thinking: Optional[bool] = None,
              reasoning_effort: Optional[str] = None, tools: Optional[List[Any]] = None,
              request_context: Optional[Dict[str, Any]] = None, stream: bool = False) -> Any:
        return self._up("models.infer", provider=provider, model_name=model_name, messages=_jsonable(messages),
                        kwargs=options(model_settings=model_settings, temperature=temperature, max_tokens=max_tokens, stop=stop,
            enable_thinking=enable_thinking, reasoning_effort=reasoning_effort, tools=tools,
            request_context=request_context, stream=True if stream else None))["result"]

    def stream(self, provider: str, model_name: str, messages: List[Any], *,
               model_settings: Optional[Dict[str, Any]] = None, temperature: Optional[float] = None,
               max_tokens: Optional[int] = None, stop: Any = None, enable_thinking: Optional[bool] = None,
               reasoning_effort: Optional[str] = None, tools: Optional[List[Any]] = None,
               request_context: Optional[Dict[str, Any]] = None) -> Any:
        return self._up("models.stream", provider=provider, model_name=model_name, messages=_jsonable(messages),
                        kwargs=options(model_settings=model_settings, temperature=temperature, max_tokens=max_tokens, stop=stop,
            enable_thinking=enable_thinking, reasoning_effort=reasoning_effort, tools=tools,
            request_context=request_context))["result"]


class RemoteWorkflowsHelper(_Helper):
    """``motet.workflows`` over the session."""

    def list(self) -> List[str]:
        return list(self._up("workflows.list")["workflows"])

    def get(self, workflow_id: str) -> Optional[Dict[str, Any]]:
        return self._up("workflows.get", workflow_id=workflow_id)["workflow"]

    def run(self, workflow_id: str, context: Optional[Dict[str, Any]] = None, *, workflow_name: Optional[str] = None,
            description: Optional[str] = None, max_parallel_steps: Optional[int] = None,
            enable_parallel_execution: Optional[bool] = None, retry_failed_steps: Optional[bool] = None,
            max_step_retries: Optional[int] = None, handback_tools: Optional[List[Dict[str, Any]]] = None,
            conversation_scope: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> Any:
        return self._up("workflows.run", workflow_id=workflow_id, context=_jsonable(context), kwargs=options(
            workflow_name=workflow_name, description=description, max_parallel_steps=max_parallel_steps,
            enable_parallel_execution=enable_parallel_execution, retry_failed_steps=retry_failed_steps,
            max_step_retries=max_step_retries, handback_tools=handback_tools,
            conversation_scope=conversation_scope, metadata=metadata))["result"]

    def start(self, workflow_id: str, context: Optional[Dict[str, Any]] = None, *, workflow_name: Optional[str] = None,
              description: Optional[str] = None, max_parallel_steps: Optional[int] = None,
              enable_parallel_execution: Optional[bool] = None, retry_failed_steps: Optional[bool] = None,
              max_step_retries: Optional[int] = None, handback_tools: Optional[List[Dict[str, Any]]] = None,
              conversation_scope: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> str:
        return str(self._up("workflows.start", workflow_id=workflow_id, context=_jsonable(context), kwargs=options(
            workflow_name=workflow_name, description=description, max_parallel_steps=max_parallel_steps,
            enable_parallel_execution=enable_parallel_execution, retry_failed_steps=retry_failed_steps,
            max_step_retries=max_step_retries, handback_tools=handback_tools,
            conversation_scope=conversation_scope, metadata=metadata))["run_id"])

    def status(self, run_id: str) -> Dict[str, Any]:
        return dict(self._up("workflows.status", run_id=run_id)["status"])

    def cancel(self, run_id: str, *, reason: Optional[str] = None) -> Dict[str, Any]:
        return dict(self._up("workflows.cancel", run_id=run_id, reason=reason)["result"])


class RemoteSchedulesHelper(_Helper):
    """``motet.schedules`` over the session."""

    def create(self, target_command_type: str, target_command_data: Dict[str, Any], schedule_type: str, *,
               run_as: Optional[str] = None, max_executions: Optional[int] = None, recurring_until: Any = None,
               name: Optional[str] = None, scheduled_at: Any = None, delay_seconds: Optional[int] = None,
               cron_expression: Optional[str] = None, interval_seconds: Optional[int] = None,
               timezone: Optional[str] = None,
               timeout_seconds: Optional[int] = None, priority: Optional[int] = None, max_retries: Optional[int] = None,
               schedule_context: Optional[Dict[str, Any]] = None) -> Any:
        return self._up("schedules.create", target_command_type=target_command_type,
                        target_command_data=_jsonable(target_command_data or {}), schedule_type=schedule_type,
                        run_as=run_as, kwargs=options(
                            max_executions=max_executions, recurring_until=recurring_until, name=name,
                            scheduled_at=scheduled_at, delay_seconds=delay_seconds, cron_expression=cron_expression,
                            interval_seconds=interval_seconds, timezone=timezone, timeout_seconds=timeout_seconds,
                            priority=priority,
                            max_retries=max_retries, schedule_context=schedule_context))["result"]

    def list(self, *, run_as: Optional[str] = None, status: Optional[str] = None) -> List[Any]:
        return list(self._up("schedules.list", run_as=run_as, status=status)["schedules"])

    def get(self, schedule_id: str, *, run_as: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return self._up("schedules.get", schedule_id=schedule_id, run_as=run_as)["schedule"]

    def suspend(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        return dict(self._up("schedules.suspend", schedule_id=schedule_id, run_as=run_as)["result"])

    def resume(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        return dict(self._up("schedules.resume", schedule_id=schedule_id, run_as=run_as)["result"])

    def cancel(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        return dict(self._up("schedules.cancel", schedule_id=schedule_id, run_as=run_as)["result"])

    def delete(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]:
        return dict(self._up("schedules.delete", schedule_id=schedule_id, run_as=run_as)["result"])


class RemoteCommandsHelper(_Helper):
    """``motet.commands`` over the session."""

    def list(self, bundle_id: Optional[str] = None) -> List[str]:
        return list(self._up("commands.list", bundle_id=bundle_id)["commands"])

    def get(self, command_type: str) -> Optional[RemoteCommandHandle]:
        row = self._up("commands.get", command_type=command_type)["command"]
        return RemoteCommandHandle(row) if row else None

    def run(self, command_type: str, data: Any, *, timeout_seconds: Optional[int] = None, priority: Optional[int] = None,
            max_retries: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> Any:
        result = self._up("commands.run", command_type=command_type, data=_data(data),
                          kwargs=options(timeout_seconds=timeout_seconds, priority=priority, max_retries=max_retries, metadata=metadata))
        self._motet._note_metadata(result.get("metadata"))
        return result["result"]


class RemoteConversationsHelper(_Helper):
    """``motet.conversations`` over the session."""

    def list(self, limit: int = 100, agent_id: Optional[str] = None, surface_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return list(self._up("conversations.list", limit=limit, agent_id=agent_id, surface_id=surface_id)["conversations"])

    def get(self, conversation_id: str, cursor: Optional[str] = None, page_size: int = 50) -> Dict[str, Any]:
        return dict(self._up("conversations.get", conversation_id=conversation_id, cursor=cursor,
                             page_size=page_size)["conversation"])

    def clear(self, conversation_id: str) -> Dict[str, Any]:
        return dict(self._up("conversations.clear", conversation_id=conversation_id)["result"])

    def register(self, conversation_id: str, title: Optional[str] = None, agent_id: Optional[str] = None,
                 surface_id: Optional[str] = None) -> Dict[str, Any]:
        return dict(self._up("conversations.register", conversation_id=conversation_id, title=title,
                             agent_id=agent_id, surface_id=surface_id)["result"])

    def rename(self, conversation_id: str, title: str) -> Dict[str, Any]:
        return dict(self._up("conversations.rename", conversation_id=conversation_id, title=title)["result"])

    def search(self, query: str, *, limit: int = 5, since: Any = None, until: Any = None,
               include_current: bool = False, include_older: bool = False) -> ConversationSearchResult:
        row = self._up("conversations.search", query=query, limit=limit, since=_jsonable(since),
                       until=_jsonable(until), include_current=include_current,
                       include_older=include_older)["result"]
        return ConversationSearchResult.model_validate(row)


class RemoteVaultHelper(_Helper):
    """``motet.vault`` over the session; identity is the call's, and the runtime maps a bundle's own names to its space."""

    def get_credential(self, credential_key: str, *, scope: Optional[str] = None,
                       credential_type: Optional[str] = None,
                       required_scopes: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        return self._up("vault.get_credential", credential_key=credential_key, kwargs=options(
            scope=scope, credential_type=credential_type, required_scopes=required_scopes))["credential"]

    def store_credential(self, credential_key: str, credential_data: Dict[str, Any], *,
                         scope: Optional[str] = None, credential_type: Optional[str] = None) -> bool:
        return bool(self._up("vault.store_credential", credential_key=credential_key,
                             credential_data=_jsonable(credential_data or {}), kwargs=options(
                                 scope=scope, credential_type=credential_type))["stored"])

    def delete_credential(self, credential_key: str, *, scope: Optional[str] = None) -> bool:
        return bool(self._up("vault.delete_credential", credential_key=credential_key,
                             kwargs=options(scope=scope))["deleted"])

    def get_shared_credential(self, name: str, *, credential_type: Optional[str] = None,
                              required_scopes: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        return self._up("vault.get_shared_credential", credential_key=name, kwargs=options(
            credential_type=credential_type, required_scopes=required_scopes))["credential"]

    def get_api_key(self, service_name: str) -> Optional[str]:
        return self._up("vault.get_api_key", service_name=service_name)["api_key"]

    def get_bearer_token(self, service_name: str) -> Optional[str]:
        return self._up("vault.get_bearer_token", service_name=service_name)["token"]



class RemoteLockboxHelper(_Helper):
    """``motet.lockbox`` over the session: the calling person's entry, asked for at every use and never kept."""

    def use(self, entry: str) -> LockboxEntry:
        return entry_from_answer(entry, self._up("lockbox.use", entry=entry)["use"])


class RemoteEventBus(_Helper):
    """``motet.events`` over the session: publish."""

    def publish(self, event: Dict[str, Any]) -> None:
        self._motet.publish_event(event)


class RemoteArtifactStore(_Helper):
    """``motet.artifact_store`` over the session; payloads cross as bytes attachments, text or JSON."""

    @staticmethod
    def _meta(row: Any) -> Optional[ArtifactMetadata]:
        return ArtifactMetadata.model_validate(row) if isinstance(row, dict) else None

    def put(self, payload: Union[Dict[str, Any], str, bytes], content_type: str = "application/json",
            metadata: Optional[Dict[str, Any]] = None, ttl_seconds: Optional[int] = None, kind: str = "unknown",
            source_artifact_id: Optional[str] = None) -> str:
        return str(self._up("artifacts.put", payload=_jsonable(payload), content_type=content_type,
                            metadata=_jsonable(metadata), ttl_seconds=ttl_seconds,
                            kind=str(getattr(kind, "value", kind)), source_artifact_id=source_artifact_id)["artifact_id"])

    def get(self, artifact_id: str) -> Optional[Any]:
        result = self._up("artifacts.get", artifact_id=artifact_id)
        return result["payload"] if result.get("present") else None

    def get_range(self, artifact_id: str, start: int, end: int) -> Optional[bytes]:
        payload = self._up("artifacts.get_range", artifact_id=artifact_id, start=int(start), end=int(end))["payload"]
        return bytes(payload) if isinstance(payload, (bytes, bytearray)) else payload

    def get_metadata(self, artifact_id: str) -> Optional[ArtifactMetadata]:
        return self._meta(self._up("artifacts.get_metadata", artifact_id=artifact_id)["metadata"])

    def update_metadata(self, artifact_id: str, metadata_patch: Dict[str, Any]) -> Optional[ArtifactMetadata]:
        return self._meta(self._up("artifacts.update_metadata", artifact_id=artifact_id,
                                   metadata_patch=_jsonable(metadata_patch or {}))["metadata"])

    def list(self, kind: Optional[str] = None, conversation_id: Optional[str] = None,
             source_artifact_id: Optional[str] = None, limit: int = 50, offset: int = 0) -> List[ArtifactMetadata]:
        rows = self._up("artifacts.list", kind=None if kind is None else str(getattr(kind, "value", kind)),
                        conversation_id=conversation_id, source_artifact_id=source_artifact_id, limit=int(limit),
                        offset=int(offset))["artifacts"]
        return [m for m in (self._meta(r) for r in rows) if m is not None]

    def delete(self, artifact_id: str) -> bool:
        return bool(self._up("artifacts.delete", artifact_id=artifact_id)["deleted"])

    def find_derived(self, source_artifact_id: str, kind: str) -> Optional[ArtifactMetadata]:
        return self._meta(self._up("artifacts.find_derived", source_artifact_id=source_artifact_id,
                                   kind=str(getattr(kind, "value", kind)))["metadata"])


class RemoteObservation:
    """One ``observe_events`` block: a streamed upcall whose parts are delivered on this thread."""

    def __init__(self, motet: "RemoteMotetContext", event_types: Set[str], callback: Callable[[Any], None],
                 priority: Optional[int], custom_filter: Optional[Callable[[Any], bool]]) -> None:
        self._motet = motet
        self._event_types = sorted(str(t) for t in (event_types or []))
        self._callback = callback
        self._priority = int(getattr(priority, "value", priority)) if priority is not None else None
        self._filter = custom_filter
        self._parts: "queue.Queue[Tuple[Any, bool]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self.subscription: str = ""
        self.dropped = 0
        self.delivered = 0

    def _on_part(self, part: Any, last: bool) -> None:
        self._parts.put((part, last))

    def _run(self) -> None:
        while True:
            part, last = self._parts.get()
            if isinstance(part, dict) and isinstance(part.get("event"), dict):
                event = RemoteEvent(part["event"])
                try:
                    if self._filter is None or self._filter(event):
                        self.delivered += 1
                        self._callback(event)
                except Exception as exc:  # a callback's failure is the bundle's; log, keep observing
                    self._motet._log("warning", "observe_events_callback_failed",
                                     {"error": f"{type(exc).__name__}: {exc}"})
            if isinstance(part, dict) and part.get("closed"):
                self.dropped = int(part.get("dropped") or 0)
                return
            if last:
                return

    def __enter__(self) -> "RemoteObservation":
        first = self._motet._upcall_stream(
            "events.observe",
            {"event_types": self._event_types, "priority": self._priority, "window": wire.STREAM_WINDOW},
            self._on_part,
        )
        self.subscription = str((first or {}).get("subscription") or "")
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"observe-{self.subscription[:8]}")
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if self.subscription:
            try:
                self._motet._notify("events.unobserve", {"subscription": self.subscription})
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            if self._thread.is_alive():
                self._parts.put(({"closed": True}, True))
        return False


class RemoteMotetContext:
    """The ``MotetContext`` of one call in a bundle process; every helper is an upcall."""

    def __init__(self, session: Session, call: str, context: Dict[str, Any]) -> None:
        self._session = session
        self._call = call
        self._context = dict(context or {})
        self._metadata: Dict[str, Any] = dict(self._context.get("metadata") or {})
        self._last_metadata: Optional[CommandMetadata] = None
        self._cancelled = False
        # A tool's live output: held per stream, sent about every TOOL_OUTPUT_INTERVAL_S within its budget.
        self._tool_output_lock = threading.Lock()
        self._tool_output_text: Dict[str, str] = {name: "" for name in TOOL_OUTPUT_STREAMS}
        self._tool_output_skipped: Dict[str, int] = {name: 0 for name in TOOL_OUTPUT_STREAMS}
        self._tool_output_sent_at = 0.0
        self._tool_output_budget = ToolOutputBudget()
        self._state = RemoteStateHelper(self)
        self._memory = RemoteMemoryHelper(self)
        self._tools = RemoteToolsHelper(self)
        self._agents = RemoteAgentsHelper(self)
        self._models = RemoteModelsHelper(self)
        self._workflows = RemoteWorkflowsHelper(self)
        self._schedules = RemoteSchedulesHelper(self)
        self._commands = RemoteCommandsHelper(self)
        self._conversations = RemoteConversationsHelper(self)
        self._vault = RemoteVaultHelper(self)
        self._lockbox = RemoteLockboxHelper(self)
        self._events = RemoteEventBus(self)
        self._artifacts = RemoteArtifactStore(self)

    # --- session ---

    @property
    def call_id(self) -> str:
        return self._call

    def _cancel(self) -> None:
        """The runtime cancelled this call: every later upcall raises without a round trip."""
        self._cancelled = True

    def _upcall(self, method: str, params: Dict[str, Any]) -> Any:
        if self._cancelled:
            raise CallCancelled(wire.E_CANCELLED, f"call {self._call} was cancelled")
        return self._session.upcall(self._call, method, params)

    def _upcall_stream(self, method: str, params: Dict[str, Any], on_part: Callable[[Any, bool], None]) -> Any:
        if self._cancelled:
            raise CallCancelled(wire.E_CANCELLED, f"call {self._call} was cancelled")
        return self._session.upcall_stream(self._call, method, params, on_part)

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        if self._cancelled:
            return
        self._session.notify(self._call, method, params)

    def _log(self, level: str, event: str, fields: Dict[str, Any]) -> None:
        try:
            self._session.notify(self._call, "log", {"level": level, "event": event, "fields": _jsonable(fields)})
        except Exception:
            pass

    def _note_metadata(self, metadata: Any) -> None:
        if isinstance(metadata, dict):
            try:
                self._last_metadata = CommandMetadata.model_validate(metadata)
            except Exception:
                self._last_metadata = None

    # --- identity ---

    @property
    def task_id(self) -> str:
        return str(self._context.get("task_id") or "")

    @property
    def conversation_id(self) -> str:
        return str(self._context.get("conversation_id") or "")

    @property
    def command_id(self) -> str:
        return str(self._context.get("command_id") or "")

    @property
    def tenant_id(self) -> str:
        return str(self._context.get("tenant_id") or "")

    @property
    def principal_id(self) -> str:
        return str(self._context.get("principal_id") or "")

    @property
    def project_id(self) -> str:
        return str(self._context.get("project_id") or "")

    @property
    def bundle_id(self) -> Optional[str]:
        return str(self._context.get("bundle_id") or "") or None

    @property
    def metadata(self) -> Dict[str, Any]:
        """The command's metadata as the call received it (a live dict local to this process)."""
        return self._metadata

    @property
    def stream_key(self) -> str:
        return str(self._context.get("stream_key") or "")

    @property
    def replaying(self) -> bool:
        return bool(self._upcall("context.replaying", {})["replaying"])

    # --- resources ---

    @property
    def state(self) -> RemoteStateHelper:
        return self._state

    @property
    def memory(self) -> RemoteMemoryHelper:
        return self._memory

    @property
    def tools(self) -> RemoteToolsHelper:
        return self._tools

    @property
    def agents(self) -> RemoteAgentsHelper:
        return self._agents

    @property
    def models(self) -> RemoteModelsHelper:
        return self._models

    @property
    def workflows(self) -> RemoteWorkflowsHelper:
        return self._workflows

    @property
    def schedules(self) -> RemoteSchedulesHelper:
        return self._schedules

    @property
    def commands(self) -> RemoteCommandsHelper:
        return self._commands

    @property
    def conversations(self) -> RemoteConversationsHelper:
        return self._conversations

    @property
    def vault(self) -> RemoteVaultHelper:
        return self._vault

    @property
    def lockbox(self) -> RemoteLockboxHelper:
        return self._lockbox

    @property
    def events(self) -> RemoteEventBus:
        return self._events

    @property
    def artifact_store(self) -> RemoteArtifactStore:
        return self._artifacts

    # --- helpers ---

    def resolve_conversation_id(self, explicit_id: Optional[str] = None) -> str:
        return explicit_id or self.conversation_id or ""

    def log_fields(self, **extra: Any) -> Dict[str, Any]:
        return {"tenant_id": self.tenant_id, "principal_id": self.principal_id, "project_id": self.project_id,
                "task_id": self.task_id, "command_id": self.command_id, **extra}

    def observe_events(self, event_types: Any, callback: Any, priority: Optional[int] = None,
                       custom_filter: Optional[Any] = None) -> RemoteObservation:
        return RemoteObservation(self, set(event_types or ()), callback, priority, custom_filter)

    # --- streaming ---

    def _check_stream(self, event: str, stream_key: Optional[str]) -> None:
        """Raise ``PermissionError`` for a write the runtime refuses (``motet_sdk.streams``), before it leaves."""
        check_stream_write(event, tenant_id=self.tenant_id, task_id=self.task_id, stream_key=stream_key)

    def ensure_stream(self, ttl_seconds: int = 3600, stream_key: Optional[str] = None) -> None:
        self._check_stream("", stream_key)
        self._notify("stream.ensure", {"ttl_seconds": bundle_stream_ttl(ttl_seconds), "stream_key": stream_key})

    def stream_event(self, event_type: str, stream_key: Optional[str] = None, **fields: Any) -> None:
        self._check_stream(str(event_type or ""), stream_key)
        self._notify("stream.event", {"event_type": event_type, "stream_key": stream_key, "fields": _jsonable(fields)})

    def stream_token(self, token: str, stream_key: Optional[str] = None) -> None:
        self._check_stream("token", stream_key)
        self._notify("stream.token", {"token": str(token), "stream_key": stream_key})

    def tool_output(self, text: str, stream: str = "stdout") -> None:
        if stream not in TOOL_OUTPUT_STREAMS:
            raise ValueError(f"stream must be one of {', '.join(TOOL_OUTPUT_STREAMS)}, not {stream!r}")
        with self._tool_output_lock:
            self._tool_output_text[stream], dropped = keep_tail(self._tool_output_text[stream] + str(text))
            self._tool_output_skipped[stream] += dropped
            if time.monotonic() - self._tool_output_sent_at >= TOOL_OUTPUT_INTERVAL_S:
                self._send_tool_output()

    def flush_tool_output(self) -> None:
        """Send the live output still held; the host calls it when the call's body ends, before the reply."""
        with self._tool_output_lock:
            self._send_tool_output()

    def _send_tool_output(self) -> None:
        self._tool_output_sent_at = time.monotonic()
        for name in TOOL_OUTPUT_STREAMS:
            text, skipped = self._tool_output_text[name], self._tool_output_skipped[name]
            self._tool_output_text[name], self._tool_output_skipped[name] = "", 0
            if text or skipped:
                for piece in self._tool_output_budget.take(name, text, skipped):
                    self._notify("tool_output.send", piece)

    def publish_event(self, event: Dict[str, Any]) -> None:
        event = dict(event or {})
        event["kind"] = namespaced_kind(str(getattr(self._session, "namespace", "") or ""), event.get("kind"))
        event = event_for_tenant(event, self.tenant_id)
        self._notify("events.publish", {"event": _jsonable(event)})

    # --- response helpers ---

    def add_warning(self, message: str) -> None:
        text = str(message).strip()
        if text:
            self._notify("warning", {"message": text})

    @property
    def last_metadata(self) -> Optional[CommandMetadata]:
        return self._last_metadata

    # --- composition ---

    def do(self, command: Any, data: Any = None, *, suspend: bool = False,
           command_template: Optional[Dict[str, Any]] = None, timeout_seconds: Optional[int] = None, priority: Optional[int] = None,
           max_retries: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> Any:
        result = self._upcall("compose.do", {
            "command": command_name(command), "data": _data(data), "suspend": bool(suspend),
            "command_template": _jsonable(command_template),
            "kwargs": options(timeout_seconds=timeout_seconds, priority=priority, max_retries=max_retries, metadata=metadata),
        })
        self._note_metadata(result.get("metadata"))
        return result["data"]

    def join(self, command_data_pairs: List[Any], *, raise_on_first_error: Optional[bool] = None,
             suspend: bool = False, fail_fast: bool = False, timeout_seconds: Optional[int] = None, priority: Optional[int] = None,
             max_retries: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> List[Any]:
        children = []
        for item in command_data_pairs:
            if isinstance(item, tuple) and len(item) == 2:
                children.append({"command": command_name(item[0]), "data": _data(item[1])})
            else:
                raise ValueError("join takes (command, data) tuples; a command is a function, a handle or a name")
        if raise_on_first_error is not None:
            fail_fast = bool(raise_on_first_error)
        result = self._upcall("compose.join", {
            "commands": children, "fail_fast": bool(fail_fast), "suspend": bool(suspend),
            "kwargs": options(timeout_seconds=timeout_seconds, priority=priority, max_retries=max_retries, metadata=metadata),
        })
        self._note_metadata(result.get("metadata"))
        return list(result["results"])

    def apply(self, command: Any, inputs: List[Any], *, command_template: Optional[Dict[str, Any]] = None,
              batch_size: Optional[int] = None, suspend: bool = False, timeout_seconds: Optional[int] = None, priority: Optional[int] = None,
              max_retries: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> List[Any]:
        result = self._upcall("compose.apply", {
            "command": command_name(command), "inputs": [_data(i) for i in (inputs or [])],
            "command_template": _jsonable(command_template), "batch_size": batch_size, "suspend": bool(suspend),
            "kwargs": options(timeout_seconds=timeout_seconds, priority=priority, max_retries=max_retries, metadata=metadata),
        })
        self._note_metadata(result.get("metadata"))
        return list(result["results"])

    def maybe(self, command: Any, data: Any = None, *, suspend: bool = False,
              command_template: Optional[Dict[str, Any]] = None, timeout_seconds: Optional[int] = None, priority: Optional[int] = None,
              max_retries: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
        result = self._upcall("compose.maybe", {
            "command": command_name(command), "data": _data(data), "suspend": bool(suspend),
            "command_template": _jsonable(command_template),
            "kwargs": options(timeout_seconds=timeout_seconds, priority=priority, max_retries=max_retries, metadata=metadata),
        })
        self._note_metadata(result.get("metadata"))
        return result.get("data"), result.get("error")

    def dispatch(self, commands: List[Any], max_parallel: Optional[int] = None, *,
                 timeout_seconds: Optional[int] = None, priority: Optional[int] = None,
                 max_retries: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> List[str]:
        children = []
        for item in commands:
            if isinstance(item, tuple) and len(item) == 2:
                children.append({"command": command_name(item[0]), "data": _data(item[1])})
            else:
                raise ValueError("dispatch takes (command, data) tuples; a command is a function, a handle or a name")
        return list(self._upcall("compose.dispatch", {
            "commands": children, "max_parallel": max_parallel, "kwargs": options(timeout_seconds=timeout_seconds, priority=priority, max_retries=max_retries, metadata=metadata),
        })["command_ids"])


__all__ = [
    "RemoteArtifactStore",
    "RemoteCommandHandle",
    "RemoteEvent",
    "RemoteEventBus",
    "RemoteMotetContext",
    "RemoteObservation",
    "RemoteToolInfo",
    "Session",
    "command_name",
    "exception_for_error",
]
