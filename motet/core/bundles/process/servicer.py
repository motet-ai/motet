"""
Motet - Bundle process upcall servicer

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Answers every upcall a bundle process makes for a call with the
    command's real ``MotetContext``. Before a helper runs, the bundle's
    permission policy answers for the upcall
    (``motet_sdk.permissions.upcall_refusal``: the area each method
    reaches, each composed child through ``command_refusal``, under the
    block the bundle's manifest on this worker declares), so a bundle whose
    manifest does not declare an area is refused here, at the process
    boundary, with a ``bundle_process_upcall_refused`` line. A
    ``tools.execute`` of a tool bundle code never runs
    (``bundle_refused_tool``) is refused in every permission mode; the local
    runtime stand-in (``motet_sdk.local_runtime``) asks the same function,
    and the helpers' own checks stay as defense in depth. Params are validated against the
    interface description before anything runs.

    ``vault.get_credential`` / ``store_credential`` / ``delete_credential``
    reach the bundle's own credential space by short name: the name and
    scope are checked here with ``motet_sdk.bundle_credentials`` (a name
    that would leave the space is a ``ValueError``) and the real helper
    maps them to ``bundle:{bundle}:…``. ``vault.get_shared_credential`` and
    the other shared reads need the name in ``permissions.credentials``.
    A required secret that is not set comes back as ``BundleSecretMissing``
    with its bundle and name.

    ``lockbox.use`` is served only where the seat holds the process to its
    declared hosts. A state that gives no value is kept for the call, so a
    tool that lets ``LockboxEntryUnavailable`` through is answered with the
    person's card (``auth_required``): Connect, Allow or Reconnect, and for
    ``needs_scopes`` the Reconnect that asks for the missing scopes
    (``lockbox_ask.scopes_card``).

    Composition upcalls (``compose.*``, ``commands.run``) resolve the child
    by its registered name through ``motet.commands.get``, refuse one that
    is internal (``motet.core.commands.open_to``) whatever the manifest
    lists, and run the real ``do`` / ``join`` / ``apply`` / ``maybe`` / ``dispatch``, so
    journaling, suspension and the grant travel as they do for core
    commands. A suspended wait raises the runtime's ``CommandSuspended``
    through ``Suspended`` on the wire; the call's thread keeps the
    exception and re-raises it once the process has answered the call.

    ``events.observe`` is a streamed reply: the policy first answers for the
    kinds asked (``events: observe``), then the runtime registers a
    ``TemporaryObserver`` filtered by event type, and narrowed to the
    bundle's own scope unless it declares ``observe_scope: tenant``, and
    writes each event as a part; the bundle's own filter and callback run
    in its process. Subscriptions belong to the call and are closed when it
    ends.

    ``events.publish`` is a notification served by the call's
    ``publish_event``, which publishes as the command's tenant, only in the
    bundle's ``{bundle}.*`` namespace, and stamps the event's id and
    provenance (``motet_sdk.events``); a refusal is logged as
    ``bundle_process_event_refused``. The bundle's own context applies the
    same tenant and namespace rules before the notification leaves, so the
    bundle's code sees the ``PermissionError``.

    ``stream.event`` / ``stream.token`` / ``stream.ensure`` write the call's
    task stream, or a stream the bundle names, which ``task_stream_key``
    puts under ``{tenant}:stream:``. A bundle writes its own event names and
    ``token``: Motet's frames (``end``, ``suspended``, ``reasoning_step``,
    ...) and another task's response stream are refused
    (``bundle_process_stream_refused``), and ``stream.ensure``'s TTL is held
    to a minute through a day.

    ``tool_output.send`` is a bundle tool's live output: the servicer runs on
    the call's own thread, inside the seat's ``core.tool_execution``, so it
    passes the piece to that running call's card (``send_live_output``,
    within the call's ``ToolOutputBudget``); outside a tool call it is
    dropped.

Dependencies:
    - motet_sdk.permissions: the policy (``upcall_refusal``)
    - motet.core.bundles.permissions: the block the bundle's manifest on this worker declares, ``log_or_raise`` under the mode
    - motet.core.commands.context: the real helpers
    - motet_sdk.process.wire / interface: names and validation
    - motet_sdk.bundle_credentials: the bundle's own credential names

Usage:
    servicer = CallServicer(motet, session, call_id)
    servicer.serve(message)           # an upcall request: replies on the session
    servicer.notify(message)          # a notification for the call
    servicer.close()                  # ends the call's subscriptions

Notes:
    - A helper that is unavailable on this worker (no memory manager, no
      vault client) answers ``HelperError`` with a ``RuntimeError``.
    - A call's ``kwargs`` are the helper's named options and nothing else:
      the interface description lists them per method with
      ``additionalProperties: false``, so the session refuses an upcall
      naming anything else (who the work runs as, where it is routed, a
      workflow's steps) as a protocol error before it reaches here, and
      ``_kw`` passes what arrives to the helper as it is. A schedule's
      target command is checked like a composed child.
"""

from __future__ import annotations

import traceback as _traceback
import uuid
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet_sdk.process import wire
from motet_sdk.streams import ToolOutputBudget
from motet_sdk.process.interface import interface
from motet_sdk.process.served import ServedValues

from motet.core.bundles.process.session import SessionError

logger = structlog.get_logger(__name__)

# schedules.* change upcalls -> the motet.schedules method each runs.
SCHEDULE_CHANGE_UPCALLS = {"schedules.suspend": "suspend", "schedules.resume": "resume",
                           "schedules.cancel": "cancel", "schedules.delete": "delete"}


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool, bytes)):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _jsonable(value.to_dict())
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
    if hasattr(value, "value") and isinstance(getattr(value, "value"), (str, int)):
        return value.value
    return str(value)



# Options the runtime sets from the call's own context, never from the
# bundle: who the work runs as, where it is routed, which grant it carries.
# Upcalls that reach the bundle's own credential space by short name.
_SPACE_UPCALLS = frozenset({"vault.get_credential", "vault.store_credential", "vault.delete_credential"})



class UpcallRefused(PermissionError):
    """The policy refused the upcall; carries the bundle, area and reason."""

    def __init__(self, bundle_id: str, area: str, reason: str) -> None:
        super().__init__(reason)
        self.bundle_id = bundle_id
        self.area = area
        self.reason = reason


class CallServicer:
    """Serves one call's upcalls with its ``MotetContext``."""

    def __init__(self, motet: Any, session: Any, call_id: str, *, hosts_enforced: bool = False,
                 served: Optional[ServedValues] = None) -> None:
        self.motet = motet
        self.session = session
        self.call_id = call_id
        self.suspended: Optional[BaseException] = None
        # Whether this seat holds the bundle's process to the hosts it declares: no entry is served otherwise.
        self.hosts_enforced = hosts_enforced
        # The last Lockbox entry this call asked for that gave no value: what the person's card is built from.
        self.entry_unavailable: Optional[Dict[str, Any]] = None
        # The values served to the bundle's process (the manager's, shared by its calls): every upcall and
        # notification the process sends is scrubbed of them before it is served.
        self.served = served if served is not None else ServedValues()
        self._subscriptions: Dict[str, Tuple[Any, Any]] = {}
        self._tool_output_budget = ToolOutputBudget()

    # --- policy ---

    def _bundle(self) -> str:
        from motet.core.commands.context.state import running_bundle_id

        return str(running_bundle_id(self.motet) or "")

    def _check_upcall(self, method: str, params: Dict[str, Any]) -> None:
        """Refuse (or log) an upcall the bundle's manifest does not allow: ``motet_sdk.permissions.upcall_refusal``."""
        from motet_sdk.permissions import bundle_refused_tool, upcall_refusal

        from motet.core.bundles import permissions

        bundle = self._bundle()
        if not bundle:
            return
        never = bundle_refused_tool(bundle, str(params.get("name") or ""), params.get("params")) \
            if method == "tools.execute" else None
        if never:  # a tool bundle code never runs: refused in every mode
            logger.warning("bundle_process_upcall_refused", bundle_id=bundle, area=never[0], reason=never[1],
                           call=self.call_id)
            raise UpcallRefused(bundle, never[0], never[1])
        refused = upcall_refusal(bundle, method, params, permissions=permissions.declared(bundle),
                                 conversation_id=str(getattr(self.motet, "conversation_id", "") or ""))
        if refused:
            permissions.log_or_raise(bundle, refused[0], refused[1], log=logger, event="bundle_process_upcall",
                                     error=UpcallRefused, call=self.call_id)

    def _check_space_name(self, method: str, params: Dict[str, Any]) -> None:
        """A bundle's own-space upcall names a value by short name and scope (``motet_sdk.bundle_credentials``).

        The real helper maps the name into the bundle's space; checking it
        here too refuses a name that would leave the space (``bundle:…``,
        any ``:``) at the process boundary, as the local runtime does.
        """
        from motet_sdk.bundle_credentials import bundle_credential_id

        bundle = self._bundle()
        if not bundle:
            return
        kwargs = params.get("kwargs") if isinstance(params.get("kwargs"), dict) else {}
        try:
            bundle_credential_id(bundle, str(params.get("credential_key") or ""),
                                 scope=str(kwargs.get("scope") or "tenant"),
                                 principal_id=str(getattr(self.motet, "principal_id", "") or ""))
        except ValueError as exc:
            logger.warning("bundle_process_vault_name_refused", call=self.call_id, bundle_id=bundle, method=method,
                           reason=str(exc))
            raise ValueError(f"motet.{method}(): {exc}") from exc

    # --- helpers that must exist ---

    def _memory(self) -> Any:
        helper = self.motet.memory
        if helper is None:
            raise RuntimeError("memory is not available on this worker")
        return helper

    def _tools(self) -> Any:
        helper = self.motet.tools
        if helper is None:
            raise RuntimeError("tools are not available on this worker")
        return helper

    def _vault(self) -> Any:
        helper = self.motet.vault
        if helper is None:
            raise RuntimeError("the vault is not available on this worker")
        return helper

    def _lockbox_use(self, entry: str) -> Dict[str, Any]:
        """``lockbox.use``: the calling person's entry for this bundle, as the API answers it.

        Refused on a seat that does not hold the bundle's process to its
        declared hosts (a value served there could be sent anywhere). The
        answer's value is remembered for the process (``ServedValues``), so
        the seat keeps it out of what the process sends back; a state that
        gives none is remembered for the card a tool call that fails on it
        is answered with (``auth_required``).
        """
        from motet.core.security.lockbox import STATE_CONNECTED

        bundle = self._bundle()
        if not self.hosts_enforced:
            reason = (f"bundle '{bundle}' is given no Lockbox entry on this seat: nothing here holds its code to "
                      "the hosts it declares (network in config/exec.yaml)")
            logger.warning("bundle_process_upcall_refused", bundle_id=bundle, area="entries", reason=reason,
                           call=self.call_id)
            raise UpcallRefused(bundle, "entries", reason)
        answer = self.motet.lockbox.answer(entry)
        state, value = str(answer.get("state") or ""), answer.get("value")
        if state == STATE_CONNECTED and value:
            self.served.remember(str(value))
            self.entry_unavailable = None
        else:
            self.entry_unavailable = {**{k: v for k, v in answer.items() if k != "value"}, "entry": entry,
                                      "bundle_id": str(answer.get("bundle_id") or bundle)}
        return {"state": state, "value": value if state == STATE_CONNECTED else None,
                "kind": str(answer.get("kind") or ""), "account": str(answer.get("account") or ""),
                "expires_at": answer.get("expires_at") or None, "reason": str(answer.get("reason") or ""),
                "missing_scopes": [str(s) for s in answer.get("missing_scopes") or []],
                "hosts": [str(h) for h in answer.get("hosts") or []]}

    def auth_required(self, tool_name: str) -> Optional[Dict[str, Any]]:
        """The ``auth_required`` answer for a tool call that failed on an entry this call could not use; None when
        it asked for none. Built from what the API answered, never from what the bundle's code said."""
        from motet.core.commands.builtin.auth_handler import STATE_NEEDS_SCOPES, auth_card_fields
        from motet.core.security.lockbox_uses import bundle_consumer

        found = self.entry_unavailable
        if not found:
            return None
        entry, state, bundle = str(found["entry"]), str(found.get("state") or ""), str(found.get("bundle_id") or "")
        title = str(found.get("title") or entry)
        publisher = str(found.get("publisher") or "")
        who = f"{bundle} (published by {publisher})" if publisher else bundle
        hosts = [str(h) for h in found.get("hosts") or []]
        sends = ("Its code can send it only to: " + ", ".join(hosts) + ".") if hosts else "Its code reaches no network."
        if state == STATE_NEEDS_SCOPES:
            # The skills bundle's card: Reconnect asks for the missing scopes the service's sign-in offers, and the
            # new sign-in keeps what the old one held.
            from motet.core.tools.builtin.lockbox_ask import scopes_card

            card = scopes_card(entry, title, str(found.get("kind") or ""), str(found.get("reason") or ""), bundle,
                               [str(s) for s in found.get("missing_scopes") or []], skills=False)
            return {"tool_name": tool_name, "auth_required": True, "provider": entry, **card, "auth_url": None,
                    "executed": False, "execution_method": "auth_required"}
        if state == "needs_consent":
            message = f"{who} wants to use your {title} entry in this project. {sends} Allow it to continue."
        elif state == "needs_reconnect":
            message = f"{title} needs reconnecting: it stopped working. Reconnect it so {who} can use it."
        elif state == "not_a_person":
            message = f"{who} acts as the person who calls it at {title}, and this call runs as no person."
        else:
            message = (f"{who} needs your {title} entry to continue. Connect it from this prompt or in your "
                       f"Lockbox; you will then be asked to allow {bundle} to use it. {sends}")
        card = auth_card_fields({
            "service_id": entry, "display_name": title, "message": message, "state": state, "entry": entry,
            "kind": str(found.get("kind") or ""), "consumer": bundle_consumer(bundle),
            "reason": str(found.get("reason") or ""),
        })
        # No top-level 'status' key: the decorator would return it as it is, unwrapped.
        answer: Dict[str, Any] = {"tool_name": tool_name, "auth_required": True, "provider": entry, **card,
                                  "auth_url": None, "executed": False, "execution_method": "auth_required"}
        if not answer.get("reason"):
            del answer["reason"]
        return answer

    def _kw(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """The call's options for the helper: its ``kwargs`` as the interface description admitted them.

        Metadata a bundle passes is added to its command's own, without Motet's turn stamps (roles, surface,
        approvals, the handoff chain, the tool filter): bundle code can neither set them nor drop the ones its
        command carries.
        """
        from motet.core.orchestration.turn.turn_context import strip_turn_stamps

        kwargs = params.get("kwargs")
        kwargs = dict(kwargs) if isinstance(kwargs, dict) else {}
        if isinstance(kwargs.get("metadata"), dict):
            kwargs["metadata"] = {**(getattr(self.motet, "metadata", None) or {}),
                                  **strip_turn_stamps(kwargs["metadata"], source="bundle")}
        return kwargs

    def _handle(self, command_type: str) -> Any:
        from motet.core.commands.command_type_registry import command_type_registry
        from motet.core.commands.open_to import OpenTo, open_to_refusal

        handle = self.motet.commands.get(command_type)
        registration = command_type_registry.get(handle.name) if handle is not None else None
        if handle is None or registration is None:
            from motet.core.commands.response_models import CommandExecutionError

            raise CommandExecutionError(
                error_type="UnknownCommandType", message=f"Unknown command type: {command_type}", details={},
                recoverable=False, command_type=command_type, command_id="",
            )
        # Whatever the manifest lists: a command only Motet itself sends is not a bundle's to name. The
        # core.gather and core.map behind motet.join and motet.apply are sent by Motet's code and never come here.
        refused = open_to_refusal(registration, needs=OpenTo.AUTHORS)
        if refused:
            raise PermissionError(refused)
        return handle

    # --- the methods ---

    def _serve(self, method: str, p: Dict[str, Any]) -> Any:
        m = self.motet
        self._check_upcall(method, p)
        if method == "context.replaying":
            return {"replaying": bool(getattr(m, "replaying", False))}
        # state
        if method == "state.get":
            return {"value": m.state.get(p["key"], scope=p.get("scope") or "project")}
        if method == "state.set":
            return {"stored": bool(m.state.set(p["key"], p.get("value"), ttl_seconds=p.get("ttl_seconds"),
                                               scope=p.get("scope") or "project", if_absent=bool(p.get("if_absent"))))}
        if method == "state.delete":
            return {"deleted": bool(m.state.delete(p["key"], scope=p.get("scope") or "project"))}
        if method == "state.keys":
            return {"keys": list(m.state.keys(prefix=p.get("prefix") or "", scope=p.get("scope") or "project"))}
        # memory
        if method == "memory.store":
            fields = {k: p[k] for k in ("kind", "subject", "source", "entities", "confidence", "pinned",
                                        "safety_critical", "evidence_span", "scope") if p.get(k) is not None}
            return {"result": _jsonable(self._memory().store(p["text"], **fields))}
        if method == "memory.recall":
            return {"facts": _jsonable(self._memory().recall(p.get("query") or "", int(p.get("limit") or 10),
                                                             include_superseded=bool(p.get("include_superseded"))))}
        if method == "memory.forget":
            scoped = {"scope": p["scope"]} if p.get("scope") else {}
            return {"result": _jsonable(self._memory().forget(p.get("memory_ids"), description=p.get("description"),
                                                              subject=p.get("subject"), **scoped))}
        # tools
        if method == "tools.get":
            return {"tool": self._tools().describe(p["name"])}
        if method == "tools.list":
            tools = self._tools()
            return {"tools": [d for d in (tools.describe(name) for name in sorted(tools.list())) if d]}
        if method == "tools.describe":
            return {"tool": self._tools().describe(p["name"])}
        if method == "tools.execute":
            allow = set(p["allow"]) if p.get("allow") is not None else None
            deny = set(p["deny"]) if p.get("deny") is not None else None
            return {"result": _jsonable(self._tools().execute(p["name"], dict(p.get("params") or {}), allow=allow,
                                                              deny=deny, timeout=p.get("timeout")))}
        # agents
        if method == "agents.list":
            return {"agents": _jsonable(m.agents.list(principal_roles=p.get("principal_roles")))}
        if method == "agents.get":
            return {"agent": _jsonable(m.agents.get(p["agent_id"]))}
        if method == "agents.turn":
            return {"result": _jsonable(m.agents.turn(p["agent_id"], list(p.get("messages") or []), **self._kw(p)))}
        # models
        if method == "models.list":
            return {"models": _jsonable(m.models.list(provider=p.get("provider")))}
        if method == "models.get":
            return {"model": _jsonable(m.models.get(p["provider"], p["name"]))}
        if method in ("models.infer", "models.stream"):
            fn = m.models.infer if method == "models.infer" else m.models.stream
            return {"result": _jsonable(fn(p["provider"], p["model_name"], list(p.get("messages") or []), **self._kw(p)))}
        # workflows
        if method == "workflows.list":
            return {"workflows": [str(w) for w in m.workflows.list()]}
        if method == "workflows.get":
            return {"workflow": _jsonable(m.workflows.get(p["workflow_id"]))}
        if method == "workflows.run":
            return {"result": _jsonable(m.workflows.run(p["workflow_id"], context=p.get("context"), **self._kw(p)))}
        if method == "workflows.start":
            return {"run_id": str(m.workflows.start(p["workflow_id"], context=p.get("context"), **self._kw(p)))}
        if method == "workflows.status":
            return {"status": _jsonable(m.workflows.status(p["run_id"]))}
        if method == "workflows.cancel":
            return {"result": _jsonable(m.workflows.cancel(p["run_id"], reason=p.get("reason")))}
        # schedules
        if method == "schedules.create":
            return {"result": _jsonable(m.schedules.create(p["target_command_type"], dict(p.get("target_command_data") or {}),
                                                           p["schedule_type"], run_as=p.get("run_as"), **self._kw(p)))}
        if method == "schedules.list":
            return {"schedules": _jsonable(m.schedules.list(run_as=p.get("run_as"), status=p.get("status")))}
        if method == "schedules.get":
            return {"schedule": _jsonable(m.schedules.get(p["schedule_id"], run_as=p.get("run_as")))}
        if method in ("schedules.suspend", "schedules.resume", "schedules.cancel", "schedules.delete"):
            change = getattr(m.schedules, SCHEDULE_CHANGE_UPCALLS[method])
            return {"result": _jsonable(change(p["schedule_id"], run_as=p.get("run_as")))}
        # commands
        if method == "commands.list":
            return {"commands": [str(c) for c in m.commands.list(bundle_id=p.get("bundle_id"))]}
        if method == "commands.get":
            handle = m.commands.get(p["command_type"])
            return {"command": handle.to_dict() if handle is not None else None}
        if method == "commands.run":
            handle = self._handle(p["command_type"])
            result = m.do(handle, data=p.get("data") if p.get("data") is not None else {}, **self._kw(p))
            return {"result": _jsonable(result), "metadata": _jsonable(m.last_metadata)}
        # conversations
        if method == "conversations.list":
            return {"conversations": _jsonable(m.conversations.list(limit=int(p.get("limit") or 100),
                                                                     agent_id=p.get("agent_id"), surface_id=p.get("surface_id")))}
        if method == "conversations.get":
            return {"conversation": _jsonable(m.conversations.get(p["conversation_id"], cursor=p.get("cursor"),
                                                                  page_size=int(p.get("page_size") or 50)))}
        if method == "conversations.clear":
            return {"result": _jsonable(m.conversations.clear(p["conversation_id"]))}
        if method == "conversations.register":
            return {"result": _jsonable(m.conversations.register(p["conversation_id"], title=p.get("title"),
                                                                 agent_id=p.get("agent_id"), surface_id=p.get("surface_id")))}
        if method == "conversations.rename":
            return {"result": _jsonable(m.conversations.rename(p["conversation_id"], p["title"]))}
        if method == "conversations.search":
            return {"result": _jsonable(m.conversations.search(
                p["query"], limit=int(p.get("limit") or 5), since=p.get("since"), until=p.get("until"),
                include_current=bool(p.get("include_current")), include_older=bool(p.get("include_older")),
                conversation_id=p.get("conversation_id") or None))}
        # vault
        if method in _SPACE_UPCALLS:
            self._check_space_name(method, p)
        if method == "vault.get_credential":
            return {"credential": _jsonable(self._vault().get_credential(p["credential_key"], **self._kw(p)))}
        if method == "vault.get_shared_credential":
            return {"credential": _jsonable(self._vault().get_shared_credential(p["credential_key"], **self._kw(p)))}
        if method == "vault.store_credential":
            return {"stored": bool(self._vault().store_credential(p["credential_key"], dict(p.get("credential_data") or {}),
                                                                  **self._kw(p)))}
        if method == "vault.delete_credential":
            return {"deleted": bool(self._vault().delete_credential(p["credential_key"], **self._kw(p)))}
        if method == "vault.get_api_key":
            return {"api_key": self._vault().get_api_key(p["service_name"])}
        if method == "vault.get_bearer_token":
            return {"token": self._vault().get_bearer_token(p["service_name"])}
        # lockbox
        if method == "lockbox.use":
            return {"use": self._lockbox_use(str(p["entry"]))}
        # artifacts
        if method == "artifacts.put":
            return {"artifact_id": str(m.artifact_store.put(
                p["payload"], content_type=p.get("content_type") or "application/json", metadata=p.get("metadata"),
                ttl_seconds=p.get("ttl_seconds"), kind=p.get("kind") or "unknown",
                source_artifact_id=p.get("source_artifact_id"),
            ))}
        if method == "artifacts.get":
            payload = m.artifact_store.get(p["artifact_id"])
            return {"present": payload is not None, "payload": _jsonable(payload)}
        if method == "artifacts.get_range":
            return {"payload": m.artifact_store.get_range(p["artifact_id"], int(p["start"]), int(p["end"]))}
        if method == "artifacts.get_metadata":
            return {"metadata": _jsonable(m.artifact_store.get_metadata(p["artifact_id"]))}
        if method == "artifacts.update_metadata":
            return {"metadata": _jsonable(m.artifact_store.update_metadata(p["artifact_id"], dict(p.get("metadata_patch") or {})))}
        if method == "artifacts.list":
            return {"artifacts": _jsonable(m.artifact_store.list(kind=p.get("kind"), conversation_id=p.get("conversation_id"),
                                                                 source_artifact_id=p.get("source_artifact_id"),
                                                                 limit=int(p.get("limit") or 50), offset=int(p.get("offset") or 0)))}
        if method == "artifacts.delete":
            return {"deleted": bool(m.artifact_store.delete(p["artifact_id"]))}
        if method == "artifacts.find_derived":
            return {"metadata": _jsonable(m.artifact_store.find_derived(p["source_artifact_id"], p["kind"]))}
        # composition
        if method == "compose.do":
            handle = self._handle(p["command"])
            kwargs = self._kw(p)
            if p.get("command_template"):
                kwargs["command_template"] = p["command_template"]
            result = m.do(handle, data=p.get("data") if p.get("data") is not None else {}, suspend=bool(p.get("suspend")), **kwargs)
            return {"data": _jsonable(result), "metadata": _jsonable(m.last_metadata)}
        if method == "compose.maybe":
            handle = self._handle(p["command"])
            kwargs = self._kw(p)
            if p.get("command_template"):
                kwargs["command_template"] = p["command_template"]
            data, error = m.maybe(handle, data=p.get("data") if p.get("data") is not None else {},
                                  suspend=bool(p.get("suspend")), **kwargs)
            return {"data": _jsonable(data), "error": _jsonable(error), "metadata": _jsonable(m.last_metadata)}
        if method == "compose.join":
            pairs = []
            for child in p.get("commands") or []:
                handle = self._handle(child["command"])
                pairs.append((handle, child.get("data") if child.get("data") is not None else {}))
            results = m.join(pairs, fail_fast=bool(p.get("fail_fast")), suspend=bool(p.get("suspend")), **self._kw(p))
            return {"results": _jsonable(results), "metadata": _jsonable(m.last_metadata)}
        if method == "compose.apply":
            handle = self._handle(p["command"])
            inputs = list(p.get("inputs") or [])
            results = m.apply(handle, inputs, command_template=p.get("command_template"), batch_size=p.get("batch_size"),
                              suspend=bool(p.get("suspend")), **self._kw(p))
            return {"results": _jsonable(results), "metadata": _jsonable(m.last_metadata)}
        if method == "compose.dispatch":
            pairs = []
            for child in p.get("commands") or []:
                handle = self._handle(child["command"])
                pairs.append((handle, child.get("data") if child.get("data") is not None else {}))
            ids = m.dispatch(pairs, max_parallel=p.get("max_parallel"), **self._kw(p))
            return {"command_ids": [str(i) for i in ids]}
        raise LookupError(f"upcall {method!r} is not served")

    # --- streamed: events.observe ---

    def _observe(self, request_id: Any, p: Dict[str, Any]) -> None:
        stream = self.session.stream(request_id, window=int(p.get("window") or wire.STREAM_WINDOW))
        subscription = uuid.uuid4().hex

        def _on_event(event: Any) -> None:
            stream.send({"event": _jsonable(event)})

        observer = self.motet.observe_events(set(p.get("event_types") or []), _on_event, priority=p.get("priority"))
        observer.__enter__()
        self._subscriptions[subscription] = (observer, stream)
        stream.send({"subscription": subscription})

    def _stream(self, method: str, p: Dict[str, Any]) -> None:
        """Serve ``stream.ensure`` / ``stream.event`` / ``stream.token`` within the bundle's own stream rights.

        A bundle writes its own event names and ``token``, never Motet's
        frames, and never into another task's response stream
        (``motet_sdk.streams``, the rule the bundle's own context applies
        first); a refusal is logged as ``bundle_process_stream_refused`` and
        the write is dropped.
        """
        from motet_sdk.streams import bundle_stream_ttl, stream_refusal

        m = self.motet
        stream_key = p.get("stream_key") or None
        event = {"stream.event": str(p.get("event_type") or ""), "stream.token": "token"}.get(method, "")
        refusal = stream_refusal(event, tenant_id=getattr(m, "tenant_id", None),
                                 task_id=getattr(m, "task_id", None), stream_key=stream_key)
        if refusal:
            logger.warning("bundle_process_stream_refused", call=self.call_id, method=method,
                           event_type=event or None, reason=refusal)
            return
        if method == "stream.ensure":
            m.ensure_stream(ttl_seconds=bundle_stream_ttl(int(p.get("ttl_seconds") or 3600)), stream_key=stream_key)
        elif method == "stream.event":
            m.stream_event(event, stream_key=stream_key, **dict(p.get("fields") or {}))
        else:
            m.stream_token(str(p.get("token") or ""), stream_key=stream_key)

    def _tool_output(self, p: Dict[str, Any]) -> None:
        """A bundle tool's live output, onto the running tool call's card (``tool_output`` frames).

        The call is the one ``core.tool_execution`` marks on this thread, so
        the bundle never names it; outside a tool call the output is dropped.
        The runtime holds it to the same budget the bundle's context applies.
        """
        from motet.core.tools.tool_output import send_live_output

        if not send_live_output(self._tool_output_budget, str(p.get("stream") or "stdout"), str(p.get("text") or ""),
                                int(p.get("skipped") or 0), truncated=bool(p.get("truncated"))):
            logger.debug("bundle_tool_output_outside_tool_call", call=self.call_id)

    def _unobserve(self, subscription: str) -> None:
        entry = self._subscriptions.pop(subscription, None)
        if entry is None:
            return
        observer, stream = entry
        try:
            observer.__exit__(None, None, None)
        except Exception as exc:
            logger.warning("bundle_process_unobserve_failed", call=self.call_id, error=str(exc))
        stream.close()

    def close(self) -> None:
        """The call ended: every subscription it left open closes now."""
        for subscription in list(self._subscriptions):
            logger.info("bundle_process_subscription_closed_with_call", call=self.call_id, subscription=subscription)
            self._unobserve(subscription)

    # --- entry points ---

    def _error_for(self, exc: BaseException) -> Tuple[str, str, Dict[str, Any], str, Optional[int]]:
        """``(name, message, details, traceback, code)`` for an exception a helper raised."""
        from motet.core.bundles.permissions import BundlePermissionRefused
        from motet.core.commands.response_models import ApplyExecutionError, CommandExecutionError, GatherExecutionError

        tb = "".join(_traceback.format_exception(type(exc), exc, exc.__traceback__))
        if isinstance(exc, UpcallRefused):
            return wire.E_PERMISSION, exc.reason, {"bundle_id": exc.bundle_id, "area": exc.area, "reason": exc.reason}, "", None
        if isinstance(exc, BundlePermissionRefused):
            return wire.E_PERMISSION, str(exc), {"bundle_id": exc.bundle_id, "area": exc.area, "reason": str(exc)}, "", None
        if isinstance(exc, CommandExecutionError):
            details: Dict[str, Any] = {
                "error_type": exc.error_type, "message": exc.message, "details": _jsonable(exc.details),
                "recoverable": bool(exc.recoverable), "command_type": exc.command_type, "command_id": exc.command_id,
            }
            if isinstance(exc, GatherExecutionError):
                details["partial_results"] = _jsonable(exc.partial_results)
            if isinstance(exc, ApplyExecutionError):
                details.update({"total_inputs": exc.total_inputs, "successful": exc.successful, "failed": exc.failed})
            return wire.E_COMMAND_FAILED, str(exc), details, tb, None
        if isinstance(exc, LookupError) and "is not served" in str(exc):
            return wire.E_PROTOCOL, str(exc), {}, "", -32601
        from motet_sdk.bundle_credentials import BundleSecretMissing

        if isinstance(exc, BundleSecretMissing):
            return wire.E_HELPER, f"{type(exc).__name__}: {exc}", exc.details(), "", None
        return wire.E_HELPER, f"{type(exc).__name__}: {exc}", {"exception": type(exc).__name__, "message": str(exc)}, tb, None

    def serve(self, message: Dict[str, Any]) -> None:
        """Serve one upcall request and reply on the session (never raises)."""
        method = str(message.get("method") or "")
        request_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        # A value served to this process never rides an upcall: not into state, memory, an artifact or a child.
        params = self.served.scrub(params)
        if method == "events.observe":
            try:
                self._check_upcall(method, params)
                self._observe(request_id, params)
            except BaseException as exc:
                name, text, details, tb, code = self._error_for(exc)
                try:
                    self.session.reply_error(request_id, name, text, details=details, traceback=tb or None, code=code)
                except SessionError:
                    logger.info("bundle_process_upcall_reply_lost", call=self.call_id, method=method)
            return
        try:
            result = self._serve(method, params)
        except BaseException as exc:
            from motet.core.commands.continuation import CommandSuspended

            try:
                if isinstance(exc, CommandSuspended):
                    self.suspended = exc
                    self.session.reply_error(request_id, wire.E_SUSPENDED, "the wait suspended; the slice ends here")
                    return
                name, text, details, tb, code = self._error_for(exc)
                if name == wire.E_HELPER:
                    logger.warning("bundle_process_upcall_failed", call=self.call_id, method=method, error=text)
                self.session.reply_error(request_id, name, text, details=details, traceback=tb or None, code=code)
            except SessionError:
                logger.info("bundle_process_upcall_reply_lost", call=self.call_id, method=method)
            return
        try:
            self.session.reply(request_id, result)
        except SessionError:
            # The session ended while the helper ran: the call's thread hears it from its queue.
            logger.info("bundle_process_upcall_reply_lost", call=self.call_id, method=method)

    def notify(self, message: Dict[str, Any]) -> None:
        """Serve one notification for the call (streaming, publish, warnings, unobserve); never raises."""
        method = str(message.get("method") or "")
        params = message.get("params")
        # Nor an event, a stream frame, a tool's live output, a warning or a log line.
        p: Dict[str, Any] = self.served.scrub(params) if isinstance(params, dict) else {}
        m = self.motet
        try:
            if method == "events.unobserve":
                self._unobserve(str(p.get("subscription") or ""))
            elif method == "events.publish":
                self._check_upcall(method, p)
                m.publish_event(dict(p.get("event") or {}))
            elif method in ("stream.ensure", "stream.event", "stream.token"):
                self._stream(method, p)
            elif method == "tool_output.send":
                self._tool_output(p)
            elif method == "warning":
                m.add_warning(str(p.get("message") or ""))
            elif method == "log":
                logger.info("bundle_process_log", call=self.call_id, **{k: v for k, v in p.items() if k != "call"})
        except UpcallRefused:
            pass  # logged by _check_upcall; a notification has no reply
        except PermissionError as exc:
            logger.warning("bundle_process_event_refused" if method == "events.publish"
                           else "bundle_process_notification_refused",
                           call=self.call_id, method=method, error=str(exc))
        except Exception as exc:
            logger.warning("bundle_process_notification_failed", call=self.call_id, method=method,
                           error=f"{type(exc).__name__}: {exc}")


UPCALLS_SERVED: List[str] = interface().upcalls()
NOTIFICATIONS_SERVED: List[str] = [
    n for n in interface().names(direction="bundle>runtime", kind="notification")
]


__all__ = ["CallServicer", "NOTIFICATIONS_SERVED", "UPCALLS_SERVED", "UpcallRefused"]
