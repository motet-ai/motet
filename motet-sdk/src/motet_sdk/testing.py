"""
Motet SDK - Bundle Testing Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    MockMotetContext tests bundle commands without a running Motet runtime.
    Its motet.state is an in-memory MemoryState, it records what a command
    streams and publishes, and MemoryFacts, MemoryConversations,
    MemoryArtifactStore and RecordingEventBus stand in for motet.memory,
    motet.conversations, motet.artifact_store and motet.events, and
    MemoryLockbox for motet.lockbox (the calling person's entries, or the
    state each answers; the default one holds none). MemoryFacts
    and MemoryConversations return the models the runtime returns (Fact,
    StoreResult, ForgetResult, ConversationSearchResult) and are
    LocalRuntime's memory and conversations too. publish_event applies
    the runtime's event rules (motet_sdk.events): the event is recorded with
    the mock's tenant_id, an event_id and the runtime's provenance, one naming
    another tenant raises PermissionError, and with bundle_id set its kind is
    namespaced as a seat namespaces it ("order_placed" becomes
    "<bundle>.order_placed"; a kind in another namespace raises
    PermissionError). With bundle_id set, stream_event, stream_token and
    ensure_stream follow the bundle's stream rules (motet_sdk.streams): one
    of Motet's frame names or another task's response stream raises
    PermissionError. run_hibernate_wake_cycle calls the bundle's
    @motet.on_hibernate and @motet.on_wake hooks the way a worker does.

    LocalRuntime (defined in motet_sdk.local_runtime, loaded on first use)
    runs the bundle as a seat would: its bundle process against a runtime
    stand-in with local fakes behind every upcall, the seat's permission
    policy and egress rule, and every message checked against the interface
    description.

Dependencies:
    - motet_sdk.context: the protocols the mock implements
    - motet_sdk.local_runtime: LocalRuntime, imported lazily

Usage:
    from motet_sdk.testing import MemoryFacts, MemoryLockbox, MockMotetContext, LocalRuntime

    motet = MockMotetContext(tenant_id="acme", memory=MemoryFacts())
    motet = MockMotetContext(lockbox=MemoryLockbox({"github": "ghp_test", "jira": "needs_consent"}))
    with LocalRuntime("bundles/my-bundle", launcher="in-process", fresh=True) as rt:
        result = rt.call("my-bundle.hello", {"name": "x"})

Notes:
    - RunResult, CallError and LocalRuntimeError are imported from
      motet_sdk.local_runtime.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from motet_sdk.context import (
    AgentsHelper,
    ArtifactStore,
    CommandsHelper,
    ConversationsHelper,
    EventBus,
    LockboxHelper,
    MemoryHelper,
    ModelsHelper,
    SchedulesHelper,
    StateHelper,
    ToolsHelper,
    VaultHelper,
    WorkflowsHelper,
)

from motet_sdk.events import event_for_tenant, namespaced_kind, stamp_provenance
from motet_sdk.lockbox import (
    ENTRY_STATES, STATE_CONNECTED, STATE_NEEDS_CONNECTION, LockboxEntry, LockboxEntryUnavailable,
)
from motet_sdk.streams import TOOL_OUTPUT_STREAMS, ToolOutputBudget, check_stream_write
from motet_sdk.models import (
    ArtifactMetadata,
    ConversationMatch,
    ConversationPassage,
    ConversationSearchResult,
    DateRange,
    Fact,
    FactRef,
    ForgetResult,
    StoreResult,
)
from motet_sdk.state_rules import state_key, state_payload

_STATE_SCOPES = ("namespace", "project", "user", "conversation")
_CONVERSATION_TTL_SECONDS = 30 * 24 * 3600


class MemoryLockbox:
    """In-memory ``motet.lockbox`` for tests: the calling person's entries, or the state each one answers.

    ``entries`` maps an entry id to what ``use`` gives: a ``LockboxEntry``,
    a value (``"ghp_test"``), a mapping (``{"value": ..., "account":
    ...}``), or a state name (``"needs_consent"``) to exercise your
    handling of ``LockboxEntryUnavailable``. A mapping with ``state``
    raises that state with its ``reason`` and ``missing_scopes``
    (``{"state": "needs_scopes", "missing_scopes": ["gmail.send"]}``). An
    entry it does not hold answers ``needs_connection``. ``used`` lists
    the entries asked for.
    """

    def __init__(self, entries: Optional[Dict[str, Any]] = None) -> None:
        self.entries: Dict[str, Any] = dict(entries or {})
        self.used: List[str] = []

    def use(self, entry: str) -> LockboxEntry:
        self.used.append(entry)
        held = self.entries.get(entry)
        if isinstance(held, LockboxEntry):
            return held
        if isinstance(held, str) and held in ENTRY_STATES and held != STATE_CONNECTED:
            raise LockboxEntryUnavailable(entry, held)
        if isinstance(held, dict) and held.get("state") and held.get("state") != STATE_CONNECTED:
            raise LockboxEntryUnavailable(entry, str(held["state"]), str(held.get("reason") or ""),
                                          tuple(held.get("missing_scopes") or ()))
        if isinstance(held, dict) and isinstance(held.get("value"), str) and held["value"]:
            return LockboxEntry(entry=entry, value=held["value"], kind=str(held.get("kind") or "token"),
                                account=str(held.get("account") or ""), expires_at=held.get("expires_at") or None,
                                hosts=tuple(held.get("hosts") or ()))
        if isinstance(held, str) and held:
            return LockboxEntry(entry=entry, value=held, kind="token")
        raise LockboxEntryUnavailable(entry, STATE_NEEDS_CONNECTION)


class MemoryState:
    """In-memory ``motet.state`` for tests: the runtime's scopes, JSON values and TTLs, no server.

    ``identity`` returns the ids a scope is built from; MockMotetContext passes
    its own, so two contexts that share one MemoryState see each other's
    ``namespace`` state and keep their ``project``, ``user`` and
    ``conversation`` state apart, as they would on a worker.
    """

    def __init__(
        self,
        identity: Optional[Callable[[], Dict[str, str]]] = None,
        _values: Optional[Dict[Tuple[str, ...], Tuple[str, Optional[float]]]] = None,
    ) -> None:
        self._identity = identity or (lambda: {})
        self._values: Dict[Tuple[str, ...], Tuple[str, Optional[float]]] = {} if _values is None else _values

    def bound_to(self, identity: Callable[[], Dict[str, str]]) -> "MemoryState":
        """The same stored values, seen with ``identity``'s ids."""
        return MemoryState(identity, self._values)

    def _scope(self, scope: str) -> Tuple[str, ...]:
        if scope not in _STATE_SCOPES:
            raise ValueError(f"unknown state scope {scope!r}; one of {', '.join(_STATE_SCOPES)}")
        ids = self._identity()
        fields = {
            "namespace": (),
            "project": ("project_id",),
            "user": ("project_id", "principal_id"),
            "conversation": ("conversation_id",),
        }[scope]
        out = [scope]
        for field in fields:
            value = str(ids.get(field) or "").strip()
            if not value:
                raise ValueError(f"state scope {scope!r} needs a {field}; this command has none")
            out.append(value)
        return tuple(out)

    @staticmethod
    def _check_key(key: str) -> str:
        return state_key(key)

    def _live(self, slot: Tuple[str, ...]) -> Optional[str]:
        held = self._values.get(slot)
        if held is None:
            return None
        payload, expires_at = held
        if expires_at is not None and time.monotonic() >= expires_at:
            del self._values[slot]
            return None
        return payload

    def get(self, key: str, scope: str = "project") -> Any:
        payload = self._live(self._scope(scope) + (self._check_key(key),))
        return None if payload is None else json.loads(payload)

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = None,
        scope: str = "project",
        if_absent: bool = False,
    ) -> bool:
        slot = self._scope(scope) + (self._check_key(key),)
        if ttl_seconds is not None and int(ttl_seconds) < 1:
            raise ValueError("ttl_seconds is a positive number of seconds")
        payload = state_payload(value)
        ttl = int(ttl_seconds) if ttl_seconds is not None else None
        if scope == "conversation" and ttl is None:
            ttl = _CONVERSATION_TTL_SECONDS
        if if_absent and self._live(slot) is not None:
            return False
        self._values[slot] = (payload, None if ttl is None else time.monotonic() + ttl)
        return True

    def delete(self, key: str, scope: str = "project") -> bool:
        slot = self._scope(scope) + (self._check_key(key),)
        held = self._live(slot) is not None
        self._values.pop(slot, None)
        return held

    def keys(self, prefix: str = "", scope: str = "project") -> List[str]:
        base = self._scope(scope)
        names = [
            slot[-1]
            for slot in list(self._values)
            if slot[:-1] == base and self._live(slot) is not None
        ]
        return sorted(n for n in names if n.startswith(prefix or ""))


class RecordingEventBus:
    """In-memory ``motet.events`` for tests: keeps what was published, in order."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def publish(self, event: Dict[str, Any]) -> None:
        self.events.append(dict(event))


class _MockEvents:
    """``motet.events`` on ``MockMotetContext``: ``publish`` is the mock's ``publish_event``."""

    __slots__ = ("_motet",)

    def __init__(self, motet: "MockMotetContext") -> None:
        self._motet = motet

    def publish(self, event: Dict[str, Any]) -> None:
        self._motet.publish_event(event)


class MemoryArtifactStore:
    """In-memory ``motet.artifact_store`` for tests: payloads and metadata, no server.

    Artifacts belong to the identity given here, as the runtime's store is
    bound to the command's. ``list`` returns the newest first.
    """

    def __init__(
        self,
        tenant_id: str = "test-tenant",
        principal_id: str = "test-principal",
        project_id: str = "test-project",
    ) -> None:
        self._identity = {"tenant_id": tenant_id, "principal_id": principal_id, "project_id": project_id}
        self._payloads: Dict[str, Any] = {}
        self._metadata: Dict[str, ArtifactMetadata] = {}
        self._order: List[str] = []

    @staticmethod
    def _as_bytes(payload: Any) -> bytes:
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload)
        if isinstance(payload, str):
            return payload.encode("utf-8")
        return json.dumps(payload, sort_keys=True).encode("utf-8")

    def put(
        self,
        payload: Union[Dict[str, Any], str, bytes],
        content_type: str = "application/json",
        metadata: Optional[Dict[str, Any]] = None,
        ttl_seconds: Optional[int] = None,
        kind: str = "unknown",
        source_artifact_id: Optional[str] = None,
    ) -> str:
        artifact_id = uuid.uuid4().hex
        raw = self._as_bytes(payload)
        now = time.time()
        self._payloads[artifact_id] = payload
        self._metadata[artifact_id] = ArtifactMetadata(
            id=artifact_id,
            kind=str(getattr(kind, "value", kind)),
            content_type=content_type,
            bytes=len(raw),
            checksum_sha256=hashlib.sha256(raw).hexdigest(),
            created_at=now,
            expires_at=None if ttl_seconds is None else now + int(ttl_seconds),
            source_artifact_id=source_artifact_id,
            metadata=dict(metadata or {}),
            **self._identity,
        )
        self._order.append(artifact_id)
        return artifact_id

    def _live(self, artifact_id: str) -> Optional[ArtifactMetadata]:
        meta = self._metadata.get(artifact_id)
        if meta is None:
            return None
        if meta.expires_at is not None and time.time() >= meta.expires_at:
            self.delete(artifact_id)
            return None
        return meta

    def get(self, artifact_id: str) -> Optional[Any]:
        return self._payloads.get(artifact_id) if self._live(artifact_id) else None

    def get_range(self, artifact_id: str, start: int, end: int) -> Optional[bytes]:
        if self._live(artifact_id) is None:
            return None
        return self._as_bytes(self._payloads[artifact_id])[start : end + 1]

    def get_metadata(self, artifact_id: str) -> Optional[ArtifactMetadata]:
        return self._live(artifact_id)

    def update_metadata(self, artifact_id: str, metadata_patch: Dict[str, Any]) -> Optional[ArtifactMetadata]:
        meta = self._live(artifact_id)
        if meta is None:
            return None
        updated = meta.model_copy(update={"metadata": {**meta.metadata, **dict(metadata_patch or {})}})
        self._metadata[artifact_id] = updated
        return updated

    def list(
        self,
        kind: Optional[str] = None,
        conversation_id: Optional[str] = None,
        source_artifact_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[ArtifactMetadata]:
        wanted_kind = None if kind is None else str(getattr(kind, "value", kind))
        found = []
        for artifact_id in reversed(list(self._order)):
            meta = self._live(artifact_id)
            if meta is None:
                continue
            if wanted_kind is not None and meta.kind != wanted_kind:
                continue
            if conversation_id is not None and meta.metadata.get("conversation_id") != conversation_id:
                continue
            if source_artifact_id is not None and meta.source_artifact_id != source_artifact_id:
                continue
            found.append(meta)
        return found[offset : offset + limit]

    def delete(self, artifact_id: str) -> bool:
        held = artifact_id in self._metadata
        self._metadata.pop(artifact_id, None)
        self._payloads.pop(artifact_id, None)
        if artifact_id in self._order:
            self._order.remove(artifact_id)
        return held

    def find_derived(self, source_artifact_id: str, kind: str) -> Optional[ArtifactMetadata]:
        found = self.list(kind=kind, source_artifact_id=source_artifact_id, limit=1)
        return found[0] if found else None


_FACT_KINDS = ("preference", "profile", "instruction", "plan", "event", "knowledge")
_FACT_SOURCES = ("user_stated", "user_confirmed", "tool_result", "inferred")
_FORGET_CANDIDATES = 5


def _norm(text: Optional[str]) -> Optional[str]:
    return " ".join(str(text or "").lower().split()) or None


def _scope(scope: Any) -> str:
    value = str(scope or "person").strip().lower()
    if value not in ("person", "project"):
        raise ValueError(f"memory scope is one of person, project (got {scope!r})")
    return value


class MemoryFacts:
    """In-memory ``motet.memory`` for tests: facts with the runtime's result models, no server.

    ``store`` supersedes the person's current fact with the same subject
    (lower case, spaces collapsed) and names a current fact with the same
    text as ``duplicate_of``; ``recall`` matches ``query`` as a substring
    (``relevance`` 1.0) and returns the newest first; ``forget`` takes the
    facts a forgotten one superseded along and, when a ``description`` or
    ``subject`` matched nothing, returns the person's newest current facts
    as ``candidates``. Facts are not turned to the person and nothing is
    held. Pass ``facts`` to start with some, such as the project's
    (``owner="organization"``); ``facts`` reads every fact, superseded ones
    included, in the order written.

    ``scope="project"`` plays the runtime's rules for the bundle named by
    ``bundle`` (the bundle under test): an ``instruction`` or a
    ``preference``, a ``source``, ``pinned`` or ``safety_critical`` is
    refused; the fact is ``owner="organization"``,
    ``source="bundle"`` with ``bundle`` set, and ``held`` under
    ``project_facts="review"`` (the organization's default) or current under
    ``"direct"``; it replaces only this bundle's current fact on the same
    subject, and a current fact on it another writer owns holds the write
    (``conflicts_with``). ``approve(fact_id)`` makes a held one current, as
    an admin would. Held facts are never recalled. A project ``forget``
    takes this bundle's facts by id or subject. The caps and the memory
    policy's other switches are not played.
    """

    def __init__(self, facts: Optional[List[Fact]] = None, *, bundle: Optional[str] = None,
                 project_facts: str = "review") -> None:
        if project_facts not in ("review", "direct"):
            raise ValueError("project_facts is 'review' or 'direct'")
        self._lock = threading.Lock()
        self._facts: List[Fact] = []
        self._supersedes: Dict[str, List[str]] = {}
        self._bundle = bundle
        self._project_facts = project_facts
        for fact in facts or []:
            self._facts.append(fact)
            self._supersedes[fact.id] = []

    @property
    def facts(self) -> List[Fact]:
        with self._lock:
            return list(self._facts)

    def _put(self, fact: Fact) -> None:
        self._facts = [fact if f.id == fact.id else f for f in self._facts]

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
        if _scope(scope) == "project":
            if source is not None or pinned is not None or safety_critical is not None:
                raise ValueError("A bundle's project fact takes no source, pinned or safety_critical")
            return self._store_project(text, kind=kind, subject=subject)
        if source == "admin":
            raise ValueError("source 'admin' is written only by the memories API for an organization admin")
        if source is not None and source not in _FACT_SOURCES:
            raise ValueError(f"source must be one of {', '.join(_FACT_SOURCES)}")
        if kind is not None and kind not in _FACT_KINDS:
            raise ValueError(f"kind must be one of {', '.join(_FACT_KINDS)}")
        if not str(text or "").strip():
            raise ValueError("text must not be empty")
        subject = _norm(subject)
        with self._lock:
            mine = [f for f in self._facts if f.owner == "you" and f.status == "current"]
            same = next((f for f in mine if _norm(f.text) == _norm(text)), None)
            if same is not None:
                return StoreResult(id=same.id, stored=False, status="current", duplicate_of=same.id)
            now = datetime.now(timezone.utc)
            fact_id = f"fact-{len(self._facts) + 1}"
            replaced = [f for f in mine if subject and f.subject == subject]
            for old in replaced:
                self._put(old.model_copy(update={"status": "superseded", "valid_to": now, "superseded_by": fact_id}))
            self._facts.append(Fact(id=fact_id, text=text, kind=kind or "knowledge", subject=subject,
                                    source=source or "inferred", owner="you", status="current", valid_from=now))
            self._supersedes[fact_id] = [old.id for old in replaced]
        return StoreResult(id=fact_id, stored=True, status="current",
                           superseded=[FactRef(id=old.id, text=old.text) for old in replaced])

    def _project_bundle(self) -> str:
        if not self._bundle:
            raise ValueError("Project facts are written by a bundle: MemoryFacts(bundle=...) names the bundle under test")
        return self._bundle

    def _store_project(self, text: str, *, kind: Optional[str], subject: Optional[str]) -> StoreResult:
        bundle = self._project_bundle()
        if kind is not None and kind not in _FACT_KINDS:
            raise ValueError(f"kind must be one of {', '.join(_FACT_KINDS)}")
        if kind in ("instruction", "preference"):
            raise ValueError(f"A bundle cannot write a project fact of kind '{kind}'")
        if not str(text or "").strip():
            raise ValueError("text must not be empty")
        subject = _norm(subject)
        with self._lock:
            project = [f for f in self._facts if f.owner == "organization"]
            same = next((f for f in project if _norm(f.text) == _norm(text) and (
                f.status == "current" or (f.bundle == bundle and f.status == "held"))), None)
            if same is not None:
                return StoreResult(id=same.id, stored=False, status=same.status, duplicate_of=same.id)
            on_subject = [f for f in project if subject and f.subject == subject and f.status == "current"]
            mine = [f for f in on_subject if f.source == "bundle" and f.bundle == bundle]
            others = [f for f in on_subject if f not in mine]
            held = self._project_facts == "review" or bool(others)
            now = datetime.now(timezone.utc)
            fact_id = f"fact-{len(self._facts) + 1}"
            replaced = [] if held else mine
            for old in replaced:
                self._put(old.model_copy(update={"status": "superseded", "valid_to": now, "superseded_by": fact_id}))
            self._facts.append(Fact(id=fact_id, text=text, kind=kind or "knowledge", subject=subject, source="bundle",
                                    owner="organization", bundle=bundle, status="held" if held else "current",
                                    conflicts_with=[f.id for f in others], valid_from=now))
            self._supersedes[fact_id] = [old.id for old in replaced]
        return StoreResult(id=fact_id, stored=True, status="held" if held else "current",
                           superseded=[FactRef(id=old.id, text=old.text) for old in replaced])

    def approve(self, fact_id: str) -> None:
        """An admin approves a held project fact: it becomes current and replaces what it would have."""
        with self._lock:
            fact = next((f for f in self._facts if f.id == fact_id and f.status == "held"), None)
            if fact is None or fact.owner != "organization":
                raise LookupError(f"no project fact {fact_id} waiting for review")
            now = datetime.now(timezone.utc)
            replaced = [f for f in self._facts if f.status == "current" and f.owner == "organization" and (
                f.id in fact.conflicts_with or (fact.subject and f.subject == fact.subject and f.bundle == fact.bundle))]
            for old in replaced:
                self._put(old.model_copy(update={"status": "superseded", "valid_to": now, "superseded_by": fact_id}))
            self._put(fact.model_copy(update={"status": "current", "conflicts_with": []}))
            self._supersedes[fact_id] = [old.id for old in replaced]

    def recall(self, query: str = "", limit: int = 10, *, include_superseded: bool = False) -> List[Fact]:
        wanted = _norm(query)
        with self._lock:
            found = [f for f in reversed(self._facts)
                     if (f.status == "current" or (include_superseded and f.status == "superseded"))
                     and (wanted is None or wanted in (_norm(f.text) or ""))]
        relevance = 1.0 if wanted else None
        return [f.model_copy(update={"relevance": relevance}) for f in found[: max(int(limit or 1), 1)]]

    def _cascade(self, ids: List[str]) -> List[str]:
        out: List[str] = []
        queue = list(ids)
        while queue:
            for old_id in self._supersedes.get(queue.pop(0), []):
                if old_id not in ids and old_id not in out:
                    out.append(old_id)
                    queue.append(old_id)
        return out

    def forget(
        self,
        memory_ids: Optional[List[str]] = None,
        *,
        description: Optional[str] = None,
        subject: Optional[str] = None,
        scope: str = "person",
    ) -> ForgetResult:
        if _scope(scope) == "project":
            return self._forget_project(memory_ids, description=description, subject=subject)
        for name, value in (("description", description), ("subject", subject)):
            if value is not None and not value.strip():
                raise ValueError(f"{name} must not be empty")
        by_fact = bool(description or subject)
        if by_fact and memory_ids:
            raise ValueError("description and subject cannot be combined with memory_ids")
        with self._lock:
            mine = [f for f in self._facts if f.owner == "you"]
            if by_fact:
                described, named = _norm(description), _norm(subject)
                gone = [f for f in mine if f.status == "current"
                        and ((described and described in (_norm(f.text) or "")) or (named and f.subject == named))]
            else:
                ids = set(memory_ids or [])
                gone = [f for f in mine if f.id in ids]
            cascaded_ids = self._cascade([f.id for f in gone])
            by_id = {f.id: f for f in self._facts}
            cascaded = [by_id[i] for i in cascaded_ids if i in by_id and by_id[i].owner == "you"]
            dropped = {f.id for f in [*gone, *cascaded]}
            self._facts = [f for f in self._facts if f.id not in dropped]
            candidates: List[Fact] = []
            if by_fact and not gone:
                current = [f for f in reversed(self._facts) if f.owner == "you" and f.status == "current"]
                candidates = current[:_FORGET_CANDIDATES]
        return ForgetResult(forgotten=[FactRef(id=f.id, text=f.text) for f in gone],
                            cascaded=[FactRef(id=f.id, text=f.text) for f in cascaded], candidates=candidates)

    def _forget_project(self, memory_ids: Optional[List[str]], *, description: Optional[str],
                        subject: Optional[str]) -> ForgetResult:
        bundle = self._project_bundle()
        if description is not None:
            raise ValueError("A bundle forgets its project facts by memory_ids or subject, not by description")
        named = _norm(subject)
        if bool(memory_ids) == bool(named):
            raise ValueError("A bundle forgets its project facts by memory_ids or by subject (one of them)")
        with self._lock:
            mine = [f for f in self._facts if f.source == "bundle" and f.bundle == bundle]
            if memory_ids:
                gone = [f for f in mine if f.id in set(memory_ids)]
            else:
                gone = [f for f in mine if f.status in ("current", "held") and f.subject == named]
            own = {f.id for f in mine}
            cascaded_ids = [i for i in self._cascade([f.id for f in gone]) if i in own]
            by_id = {f.id: f for f in self._facts}
            cascaded = [by_id[i] for i in cascaded_ids]
            dropped = {f.id for f in [*gone, *cascaded]}
            self._facts = [f for f in self._facts if f.id not in dropped]
        return ForgetResult(forgotten=[FactRef(id=f.id, text=f.text) for f in gone],
                            cascaded=[FactRef(id=f.id, text=f.text) for f in cascaded])


def _when(value: Any) -> Optional[datetime]:
    """``value`` (a datetime or ISO 8601 string) as an aware UTC datetime; None when unset."""
    if value is None or value == "":
        return None
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


class MemoryConversations:
    """In-memory ``motet.conversations`` for tests: seeded conversations, no server.

    ``conversations`` maps a conversation id to ``{"title", "messages"}``;
    a message is ``{"role": "user" | "assistant", "content", "at"}`` (``at``
    optional, ISO 8601 or a datetime; unset is now). ``conversation_id`` is
    the conversation the command runs in. ``search`` matches ``query`` as a
    substring of each message and returns one ``ConversationMatch`` per
    conversation (``relevance`` 1.0, newest first), the command's own
    conversation left out unless ``include_current``; ``since`` / ``until``
    filter on the messages' ``at``, and date words in ``query`` are not
    read. ``get`` creates a conversation it does not know and answers its
    messages as one page (``next_cursor`` None), ``list``
    answers the command's own conversation when none is seeded.
    """

    def __init__(self, conversations: Optional[Dict[str, Dict[str, Any]]] = None, *,
                 conversation_id: str = "test-conv") -> None:
        self.conversations: Dict[str, Dict[str, Any]] = conversations if conversations is not None else {}
        self.conversation_id = conversation_id

    def list(self, limit: int = 100, agent_id: Optional[str] = None,
             surface_id: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = [{"conversation_id": cid, **record} for cid, record in self.conversations.items()
                if (agent_id is None or record.get("agent_id") == agent_id)
                and (surface_id is None or record.get("surface_id") == surface_id)]
        return (rows or [{"conversation_id": self.conversation_id, "title": "local"}])[: int(limit)]

    def get(self, conversation_id: str, cursor: Optional[str] = None, page_size: int = 50) -> Dict[str, Any]:
        record = self.conversations.setdefault(str(conversation_id), {"title": "", "messages": []})
        return {"conversation_id": str(conversation_id), **record, "next_cursor": None}

    def clear(self, conversation_id: str) -> Dict[str, Any]:
        self.conversations.setdefault(str(conversation_id), {"title": "", "messages": []})["messages"] = []
        return {"cleared": True, "conversation_id": str(conversation_id)}

    def register(self, conversation_id: str, title: Optional[str] = None, agent_id: Optional[str] = None,
                 surface_id: Optional[str] = None) -> Dict[str, Any]:
        record = self.conversations.setdefault(str(conversation_id), {"title": "", "messages": []})
        record.update({k: v for k, v in (("title", title), ("agent_id", agent_id), ("surface_id", surface_id))
                       if v is not None})
        return {"registered": True, "conversation_id": str(conversation_id)}

    def rename(self, conversation_id: str, title: str) -> Dict[str, Any]:
        record = self.conversations.setdefault(str(conversation_id), {"title": "", "messages": []})
        record["title"] = title or record.get("title")
        return {"renamed": True, "conversation_id": str(conversation_id)}

    def search(self, query: str, *, limit: int = 5, since: Optional[Any] = None, until: Optional[Any] = None,
               include_current: bool = False, include_older: bool = False,
               conversation_id: Optional[str] = None) -> ConversationSearchResult:
        wanted = str(query or "").strip().lower()
        if not wanted:
            raise ValueError("query must not be empty")
        start, end = _when(since), _when(until)
        if start is not None and end is not None and start >= end:
            raise ValueError("since must be before until")
        now = datetime.now(timezone.utc)
        matches: List[ConversationMatch] = []
        for cid, record in self.conversations.items():
            if conversation_id is not None and cid != conversation_id:
                continue
            if conversation_id is None and cid == self.conversation_id and not include_current:
                continue
            said = []
            for message in record.get("messages") or []:
                at = _when(message.get("at")) or now
                if conversation_id is None and wanted not in str(message.get("content") or "").lower():
                    continue
                if (start is not None and at < start) or (end is not None and at > end):
                    continue
                said.append((at, ConversationPassage(speaker="you" if message.get("role") == "user" else "agent",
                                                     text=str(message.get("content")))))
            if said:
                at = max(moment for moment, _ in said)
                matches.append(ConversationMatch(conversation_id=cid, title=record.get("title") or None, at=at,
                                                 date=at.date(), passages=[p for _, p in said], relevance=1.0))
        matches.sort(key=lambda m: m.at, reverse=True)
        window = DateRange(start=start, end=end) if start is not None or end is not None else None
        return ConversationSearchResult(results=matches[: max(int(limit or 1), 1)], date_range=window)


class MockMotetContext:
    """
    Test double for MotetContext.

    Use in unit tests for bundle commands. Inject the resource helpers your
    command touches, or patch methods as needed:

        motet = MockMotetContext(
            models=Mock(infer=Mock(return_value={"content": "..."})),
            tools=Mock(execute=Mock(return_value={"main_content": "..."})),
        )
        result = my_command(MyData(topic="x"), motet)

    Resource helpers left as None stay None, so a command that reaches for one
    it was not given fails loudly in the test rather than silently no-opping.
    ``state`` is the exception: it defaults to an in-memory MemoryState, which
    behaves as the runtime's does. Pass one MemoryState to several contexts to
    test state shared between commands.

    What the command streams and publishes is kept for assertions:
    ``stream_events`` (``{"event_type", "stream_key", "fields"}``),
    ``stream_tokens``, ``tool_outputs`` (a tool's live output, as its card
    would show it) and ``published_events``. Pass
    ``memory=MemoryFacts()``, ``conversations=MemoryConversations()``,
    ``artifact_store=MemoryArtifactStore()`` and
    ``events=RecordingEventBus()`` for working doubles of those four.
    """

    def __init__(
        self,
        task_id: str = "test-task",
        conversation_id: str = "test-conv",
        command_id: str = "test-cmd",
        tenant_id: str = "test-tenant",
        principal_id: str = "test-principal",
        project_id: str = "test-project",
        metadata: Optional[Dict[str, Any]] = None,
        stream_key: str = "task:test-task:response",
        memory: Optional[MemoryHelper] = None,
        tools: Optional[ToolsHelper] = None,
        models: Optional[ModelsHelper] = None,
        agents: Optional[AgentsHelper] = None,
        workflows: Optional[WorkflowsHelper] = None,
        schedules: Optional[SchedulesHelper] = None,
        commands: Optional[CommandsHelper] = None,
        conversations: Optional[ConversationsHelper] = None,
        vault: Optional[VaultHelper] = None,
        lockbox: Optional[LockboxHelper] = None,
        state: Optional[StateHelper] = None,
        events: Optional[EventBus] = None,
        artifact_store: Optional[ArtifactStore] = None,
        stack: Any = None,
        distributed_context: Any = None,
        bundle_id: Optional[str] = None,
        namespace: Optional[str] = None,
    ):
        self._bundle_id = bundle_id
        # The bundle's namespace; a one-bundle test may leave it to the bundle name.
        self._namespace = namespace or bundle_id
        self._task_id = task_id
        self._conversation_id = conversation_id
        self._command_id = command_id
        self._tenant_id = tenant_id
        self._principal_id = principal_id
        self._project_id = project_id
        self._metadata = metadata or {}
        self._stream_key = stream_key
        self._memory = memory
        self._tools = tools
        self._models = models
        self._agents = agents
        self._workflows = workflows
        self._schedules = schedules
        self._commands = commands
        self._conversations = conversations
        self._vault = vault
        self._lockbox: LockboxHelper = lockbox if lockbox is not None else MemoryLockbox()
        if state is None:
            state = MemoryState(self._state_identity)
        elif isinstance(state, MemoryState):
            state = state.bound_to(self._state_identity)
        self._state = state
        self._events = events
        self._artifact_store = artifact_store
        self.stream_events: List[Dict[str, Any]] = []
        self.stream_tokens: List[str] = []
        self.tool_outputs: List[Dict[str, Any]] = []
        self._tool_output_budget = ToolOutputBudget()
        self.published_events: List[Dict[str, Any]] = []
        self.stack = stack
        self.distributed_context = distributed_context

    @property
    def bundle_id(self) -> Optional[str]:
        return self._bundle_id

    @property
    def task_id(self) -> str:
        return self._task_id

    @property
    def conversation_id(self) -> str:
        return self._conversation_id

    @property
    def command_id(self) -> str:
        return self._command_id

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @property
    def principal_id(self) -> str:
        return self._principal_id

    @property
    def project_id(self) -> str:
        return self._project_id

    @property
    def metadata(self) -> Dict[str, Any]:
        return self._metadata

    @property
    def stream_key(self) -> str:
        return self._stream_key

    def _state_identity(self) -> Dict[str, str]:
        return {
            "project_id": self._project_id,
            "principal_id": self._principal_id,
            "conversation_id": self._conversation_id,
        }

    @property
    def state(self) -> StateHelper:
        return self._state

    @property
    def memory(self) -> Optional[MemoryHelper]:
        return self._memory

    @property
    def tools(self) -> Optional[ToolsHelper]:
        return self._tools

    @property
    def models(self) -> Optional[ModelsHelper]:
        return self._models

    @property
    def agents(self) -> Optional[AgentsHelper]:
        return self._agents

    @property
    def workflows(self) -> Optional[WorkflowsHelper]:
        return self._workflows

    @property
    def schedules(self) -> Optional[SchedulesHelper]:
        return self._schedules

    @property
    def commands(self) -> Optional[CommandsHelper]:
        return self._commands

    @property
    def conversations(self) -> Optional[ConversationsHelper]:
        return self._conversations

    @property
    def vault(self) -> Optional[VaultHelper]:
        return self._vault

    @property
    def lockbox(self) -> LockboxHelper:
        """The calling person's Lockbox: the one passed in, else a ``MemoryLockbox`` that holds no entry."""
        return self._lockbox

    @property
    def events(self) -> Optional[EventBus]:
        # As in the runtime, motet.events.publish is publish_event.
        return _MockEvents(self) if self._events is not None else None

    @property
    def artifact_store(self) -> Optional[ArtifactStore]:
        return self._artifact_store

    @property
    def replaying(self) -> bool:
        """Always False in the mock; run_resume_check exercises replay."""
        return False

    def resolve_conversation_id(self, explicit_id: Optional[str] = None) -> str:
        return explicit_id or self._conversation_id or ""

    def log_fields(self, **extra: Any) -> Dict[str, Any]:
        return {
            "tenant_id": self._tenant_id,
            "principal_id": self._principal_id,
            "project_id": self._project_id,
            "task_id": self._task_id,
            "command_id": self._command_id,
            **extra,
        }

    def observe_events(
        self,
        event_types: Any,
        callback: Any,
        priority: Optional[int] = None,
        custom_filter: Optional[Any] = None,
    ) -> Any:
        from contextlib import nullcontext
        return nullcontext()

    def _check_stream(self, event: str, stream_key: Optional[str]) -> None:
        """A bundle's stream rules (``motet_sdk.streams``), as the bundle process applies them."""
        if self._bundle_id:
            check_stream_write(event, tenant_id=self._tenant_id, task_id=self._task_id, stream_key=stream_key)

    def ensure_stream(self, ttl_seconds: int = 3600, stream_key: Optional[str] = None) -> None:
        self._check_stream("", stream_key)

    def stream_event(self, event_type: str, stream_key: Optional[str] = None, **fields: Any) -> None:
        self._check_stream(str(event_type or ""), stream_key)
        self.stream_events.append(
            {"event_type": event_type, "stream_key": stream_key or self._stream_key, "fields": dict(fields)}
        )

    def stream_token(self, token: str, stream_key: Optional[str] = None) -> None:
        self._check_stream("token", stream_key)
        self.stream_tokens.append(token)

    def tool_output(self, text: str, stream: str = "stdout") -> None:
        """Records what a tool's card would show (``tool_outputs``), within the call's budget."""
        if stream not in TOOL_OUTPUT_STREAMS:
            raise ValueError(f"stream must be one of {', '.join(TOOL_OUTPUT_STREAMS)}, not {stream!r}")
        self.tool_outputs.extend(self._tool_output_budget.take(stream, str(text)))

    def publish_event(self, event: Dict[str, Any]) -> None:
        event = dict(event or {})
        if self._namespace:
            event["kind"] = namespaced_kind(self._namespace, event.get("kind"))
        event = stamp_provenance(
            event_for_tenant(event, self._tenant_id), publisher=self._namespace, command_id=self._command_id,
            principal_id=self._principal_id, tenant_id=self._tenant_id, project_id=self._project_id,
        )
        self.published_events.append(dict(event))
        if self._events is not None:
            self._events.publish(event)

    def add_warning(self, message: str) -> None:
        pass

    @property
    def last_metadata(self) -> Optional[Any]:
        return None

    def dispatch(self, commands: List[Any], max_parallel: Optional[int] = None, **kwargs: Any) -> List[str]:
        raise NotImplementedError("MockMotetContext.dispatch() — stub in tests")

    def do(
        self,
        command: Any,
        data: Any,
        *,
        suspend: bool = False,
        command_template: Optional[Dict[str, Any]] = None,
    ) -> Any:
        raise NotImplementedError("MockMotetContext.do() — stub in tests")

    def join(
        self,
        command_data_pairs: List[Tuple[Any, Any]],
        *,
        raise_on_first_error: bool = True,
        suspend: bool = False,
    ) -> List[Any]:
        raise NotImplementedError("MockMotetContext.join() — stub in tests")

    def apply(
        self,
        command: Any,
        inputs: List[Any],
        *,
        command_template: Optional[Dict[str, Any]] = None,
        batch_size: Optional[int] = None,
        suspend: bool = False,
    ) -> List[Any]:
        raise NotImplementedError("MockMotetContext.apply() — stub in tests")

    def maybe(
        self,
        command: Any,
        data: Any,
        *,
        suspend: bool = False,
        command_template: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
        return None, {"message": "MockMotetContext.maybe() — stub in tests"}


def run_hibernate_wake_cycle(*, clear: bool = False) -> Dict[str, List[str]]:
    """Call every recorded ``on_hibernate`` hook, then every ``on_wake`` hook, as a worker does.

    Import the bundle modules that define the hooks first. A hook that raises
    fails the test (the runtime logs and skips it instead). Returns the
    qualified names called, by kind. ``clear=True`` forgets the hooks after.
    """
    from motet_sdk.motet_namespace import clear_lifecycle_hooks, recorded_lifecycle_hooks

    import asyncio
    import inspect

    called: Dict[str, List[str]] = {"on_hibernate": [], "on_wake": []}
    hooks = recorded_lifecycle_hooks()
    for kind in ("on_hibernate", "on_wake"):
        for fn in hooks.get(kind, []):
            result = fn()
            if inspect.isawaitable(result):
                asyncio.run(_await(result))
            called[kind].append(getattr(fn, "__qualname__", repr(fn)))
    if clear:
        clear_lifecycle_hooks()
    return called


async def _await(awaitable: Any) -> Any:
    return await awaitable



def __getattr__(name: str) -> Any:
    """``LocalRuntime``, imported on first use (``motet_sdk.local_runtime``)."""
    if name == "LocalRuntime":
        from motet_sdk.local_runtime import LocalRuntime

        return LocalRuntime
    raise AttributeError(f"module 'motet_sdk.testing' has no attribute {name!r}")
