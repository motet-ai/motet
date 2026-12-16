"""
Motet - MotetContext State Helper

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    ``motet.state``: a namespace's own key-value state, shared by the
    bundles of one namespace (a product's ``tools`` and ``app`` bundles see
    the same state). A value is JSON under a string key, in one of four
    scopes named for who shares it: ``namespace`` (every project in the
    tenant), ``project`` (one project, the default), ``user`` (one user in
    one project) and ``conversation`` (one conversation). The helper builds
    the Valkey key from the command's identity and the namespace of the code
    running, so bundle code names only its own key and never a tenant, a
    project, a user, a conversation or another namespace.

    Keys live in the tenant's working set (``{N}`` is the namespace; the
    ``namespace`` scope's letter is ``b``):

        {T}:bundle_state:{N}:b:{key}
        {T}:bundle_state:{N}:p:{project_id}:{key}
        {T}:bundle_state:{N}:u:{project_id}:{principal_id}:{key}
        {T}:bundle_state:{N}:c:{conversation_id}:{key}

    and each scope instance keeps a set of its keys for ``keys()``:

        {T}:bundle_state:{N}:i:{scope letter}[:{ids}]

    A value is sealed under the tenant's key before it reaches Valkey
    (``EncryptionContext.BUNDLE_STATE``; the key is bound into the AAD), and
    every write appends its change to the tenant's change log in the same
    transaction (``motet.core.records.change_log``, family
    ``bundle_state``): the sealed value with its expiry and the key set
    entry; a delete and a name ``keys()`` drops append tombstones. Keys and
    values follow ``motet_sdk.state_rules`` (a value at most 256 KB of JSON).

Dependencies:
    - motet.core.distributed.tenant_keys: the tenant prefix
    - motet.core.records.change_log: the change each write appends
    - motet.core.security.encrypted_payload_store: sealing and opening values
    - motet_sdk.state_rules: the key and value rules the SDK's doubles share
    - motet.core.workers.concurrency_primitives.WorkerLocal: the bundle whose
      tool is running on this task
    - The context's portal-aware Redis client (``PortalRedisClient``)

Usage:
    @motet.command()
    def remember(data: RememberData, motet: MotetContext) -> Dict[str, Any]:
        motet.state.set("last_run", {"at": data.at})                      # this project
        motet.state.set("draft", data.draft, scope="conversation")         # this conversation
        motet.state.set("seen", True, ttl_seconds=3600, scope="user")      # this user
        return {"keys": motet.state.keys(prefix="last_")}

    # A claim: only one caller stores the value until it expires or is deleted.
    if motet.state.set("claim", token, ttl_seconds=120, scope="namespace", if_absent=True):
        ...

Notes:
    - A claim (``if_absent=True``) is taken alone with ``SET NX`` and logged
      in a second transaction only when it was stored, so a refused claim
      changes nothing.
    - ``conversation`` state always expires: ``ttl_seconds=None`` there means
      ``DEFAULT_CONVERSATION_TTL_SECONDS``, and the scope's key set expires
      with its longest-lived key.
    - ``keys()`` drops names whose value has expired from the key set as it
      reads them.
    - A command's namespace is the one its name is under
      (``MotetContext.namespace``); a tool's is its registered name's (the
      registry wraps the call in ``running_bundle_tool`` with the bundle
      that serves it and that namespace). Code that belongs to no bundle has
      no state.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator, List, Optional, Tuple

import structlog
from motet_sdk.state_rules import state_key, state_payload

from motet.core.distributed.tenant_keys import require_tenant_id, strip_tenant_prefix, tenant_key
from motet.core.records import change_log
from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.utils.redis_decode import redis_text
from motet.core.workers.concurrency_primitives import WorkerLocal

if TYPE_CHECKING:
    from motet.core.commands.decorator import MotetContext

logger = structlog.get_logger(__name__)

STATE_PREFIX = "bundle_state:"

SCOPE_NAMESPACE = "namespace"
SCOPE_PROJECT = "project"
SCOPE_USER = "user"
SCOPE_CONVERSATION = "conversation"
SCOPES: Tuple[str, ...] = (SCOPE_NAMESPACE, SCOPE_PROJECT, SCOPE_USER, SCOPE_CONVERSATION)
DEFAULT_SCOPE = SCOPE_PROJECT

# The letters are stored in keys and bound into sealed values: they never change.
_SCOPE_LETTERS = {SCOPE_NAMESPACE: "b", SCOPE_PROJECT: "p", SCOPE_USER: "u", SCOPE_CONVERSATION: "c"}
_INDEX_LETTER = "i"

FAMILY = "bundle_state"
_PAYLOAD_SERVICE = "bundle_state"
DEFAULT_CONVERSATION_TTL_SECONDS = 30 * 24 * 3600

# The bundle (and its namespace) whose tool is running on this task. A tool
# runs inside ``core.tool_execution``, so its bundle is not the command's.
_tool_owner = WorkerLocal()


@contextmanager
def running_bundle_tool(bundle_id: Optional[str], namespace: Optional[str] = None) -> Iterator[None]:
    """Mark ``bundle_id`` (under ``namespace``) as the owner of the code running on this task until the block ends."""
    if not bundle_id:
        yield
        return
    previous = getattr(_tool_owner, "current", None)
    _tool_owner.current = (bundle_id, namespace or "")
    try:
        yield
    finally:
        if previous is None:
            if hasattr(_tool_owner, "current"):
                del _tool_owner.current
        else:
            _tool_owner.current = previous


def running_bundle_id(motet: Any) -> Optional[str]:
    """The bundle whose code is running: the tool's when a bundle tool runs, else the command's."""
    held = getattr(_tool_owner, "current", None)
    bundle_id = held[0] if held else getattr(motet, "bundle_id", None)
    return str(bundle_id) if bundle_id else None


def running_namespace(motet: Any) -> Optional[str]:
    """The namespace of the code running: the tool's when a bundle tool runs, else the command's."""
    held = getattr(_tool_owner, "current", None)
    namespace = held[1] if held else getattr(motet, "namespace", None)
    return str(namespace) if namespace else None


def _segment(value: str) -> str:
    """An id as one key segment: ``:`` cannot end it early."""
    return str(value).replace("%", "%25").replace(":", "%3A")


class MotetStateHelper:
    """A bundle's key-value state (``motet.state``). Raises on infrastructure failure; absence is None."""

    def __init__(self, motet: "MotetContext") -> None:
        self._motet = motet

    # --- keys ---

    def _redis(self) -> Any:
        redis = self._motet.redis
        if redis is None:
            raise RuntimeError("motet.state needs the worker's Redis client; this context has none")
        return redis

    def _namespace(self) -> str:
        namespace = running_namespace(self._motet) if running_bundle_id(self._motet) else None
        if not namespace:
            raise RuntimeError(
                "motet.state belongs to a bundle's namespace; the code running here was not registered by a bundle"
            )
        return str(namespace)

    def _scope_segments(self, scope: str) -> List[str]:
        if scope not in SCOPES:
            raise ValueError(f"unknown state scope {scope!r}; one of {', '.join(SCOPES)}")
        motet = self._motet
        if scope == SCOPE_NAMESPACE:
            ids: List[Tuple[str, str]] = []
        elif scope == SCOPE_PROJECT:
            ids = [("project_id", motet.project_id)]
        elif scope == SCOPE_USER:
            ids = [("project_id", motet.project_id), ("principal_id", motet.principal_id)]
        else:
            ids = [("conversation_id", motet.conversation_id)]
        segments = [_SCOPE_LETTERS[scope]]
        for field, value in ids:
            if not str(value or "").strip():
                raise ValueError(f"state scope {scope!r} needs a {field}; this command has none")
            segments.append(_segment(str(value).strip()))
        return segments

    def _base(self) -> str:
        tenant_id = require_tenant_id(self._motet.tenant_id)
        return tenant_key(tenant_id, f"{STATE_PREFIX}{_segment(self._namespace())}")

    def _names(self, scope: str) -> Tuple[str, str]:
        """(prefix of the scope's value keys, the scope's key set)."""
        base = self._base()
        segments = self._scope_segments(scope)
        return f"{base}:{':'.join(segments)}:", f"{base}:{_INDEX_LETTER}:{':'.join(segments)}"

    def _tenant_id(self) -> str:
        return require_tenant_id(self._motet.tenant_id)

    # --- sealing ---

    def _seal(self, key: str, value: Any) -> str:
        """``value`` sealed under the tenant's key for ``key``, as the string Valkey and the change log hold."""
        from motet.core.security.encrypted_payload_store import IsolationContext, get_sync_encrypted_payload_store

        mapping = get_sync_encrypted_payload_store(_PAYLOAD_SERVICE).seal_json(
            key=key, payload=value, isolation=IsolationContext(tenant_id=self._tenant_id()),
            context=EncryptionContext.BUNDLE_STATE.value,
        )
        return json.dumps(mapping, separators=(",", ":"))

    def _open(self, key: str, raw: Any) -> Any:
        from motet.core.security.encrypted_payload_store import IsolationContext, get_sync_encrypted_payload_store

        return get_sync_encrypted_payload_store(_PAYLOAD_SERVICE).decrypt_json(
            key=key, data=json.loads(redis_text(raw)), isolation=IsolationContext(tenant_id=self._tenant_id()),
            context=EncryptionContext.BUNDLE_STATE.value,
        )

    # --- operations ---

    def get(self, key: str, scope: str = DEFAULT_SCOPE) -> Any:
        """The value stored under ``key``, or None when there is none."""
        prefix, _ = self._names(scope)
        full = prefix + state_key(key)
        raw = self._redis().get(full)
        return None if raw is None else self._open(full, raw)

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = None,
        scope: str = DEFAULT_SCOPE,
        if_absent: bool = False,
    ) -> bool:
        """Store ``value`` (JSON, at most 256 KB) under ``key``; ``ttl_seconds`` expires it.

        ``if_absent=True`` stores only when the key holds nothing, atomically.
        Returns True when the value was stored.
        """
        prefix, index = self._names(scope)
        name = state_key(key)
        if ttl_seconds is not None and int(ttl_seconds) < 1:
            raise ValueError("ttl_seconds is a positive number of seconds")
        state_payload(value)
        ttl = int(ttl_seconds) if ttl_seconds is not None else None
        if scope == SCOPE_CONVERSATION and ttl is None:
            ttl = DEFAULT_CONVERSATION_TTL_SECONDS
        full = prefix + name
        sealed = self._seal(full, value)
        options: dict = {"ex": ttl} if ttl is not None else {}
        redis = self._redis()
        # A claim is taken alone and logged only once it is held: a refused claim changes nothing.
        if if_absent and not redis.set(full, sealed, nx=True, **options):
            return False
        tenant_id = self._tenant_id()
        expires_at = time.time() + ttl if ttl is not None else None
        pipe = redis.pipeline()
        if not if_absent:
            pipe.set(full, sealed, **options)
        pipe.sadd(index, name)
        change_log.put_string(pipe, tenant_id, strip_tenant_prefix(tenant_id, full), sealed, family=FAMILY,
                              expires_at=expires_at)
        change_log.add_member(pipe, tenant_id, strip_tenant_prefix(tenant_id, index), name, family=FAMILY,
                              expires_at=expires_at)
        if scope == SCOPE_CONVERSATION:
            pipe.ttl(index)
        results = pipe.execute()
        if scope == SCOPE_CONVERSATION:
            # The key set lives as long as its longest-lived key.
            remaining = int(results[-1] if results and results[-1] is not None else -1)
            if remaining < int(ttl or 0):
                redis.expire(index, int(ttl or DEFAULT_CONVERSATION_TTL_SECONDS))
        return True

    def _queue_forget(self, pipe: Any, index: str, name: str) -> None:
        tenant_id = self._tenant_id()
        change_log.delete(pipe, tenant_id, strip_tenant_prefix(tenant_id, index), family=FAMILY, member=name,
                          kind=change_log.KIND_MEMBER)

    def delete(self, key: str, scope: str = DEFAULT_SCOPE) -> bool:
        """Remove ``key``; True when it held a value."""
        prefix, index = self._names(scope)
        name = state_key(key)
        tenant_id = self._tenant_id()
        pipe = self._redis().pipeline()
        pipe.delete(prefix + name)
        pipe.srem(index, name)
        change_log.delete(pipe, tenant_id, strip_tenant_prefix(tenant_id, prefix + name), family=FAMILY,
                          kind=change_log.KIND_STRING)
        self._queue_forget(pipe, index, name)
        results = pipe.execute()
        return bool(results and int(results[0] or 0) > 0)

    def keys(self, prefix: str = "", scope: str = DEFAULT_SCOPE) -> List[str]:
        """The scope's keys that start with ``prefix``, sorted."""
        key_prefix, index = self._names(scope)
        redis = self._redis()
        names = sorted(redis_text(n) for n in (redis.smembers(index) or []))
        wanted = [n for n in names if n.startswith(prefix or "")]
        if not wanted:
            return []
        pipe = redis.pipeline()
        for name in wanted:
            pipe.exists(key_prefix + name)
        alive = pipe.execute()
        live = [name for name, present in zip(wanted, alive) if int(present or 0) > 0]
        expired = [name for name in wanted if name not in set(live)]
        if expired:
            pipe = redis.pipeline()
            pipe.srem(index, *expired)
            for name in expired:
                self._queue_forget(pipe, index, name)
            pipe.execute()
        return live
