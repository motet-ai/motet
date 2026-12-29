"""
Motet - Firecracker Worker Lifecycle Backend

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Lifecycle backend for the hibernated Firecracker worker inventory on
    self-hosted KVM. Delegates seat operations to the host agent
    (hosting/firecracker, `motet-firecracker serve`): start restores or
    CoW-clones a seat from a shelf snapshot, stop terminates or hibernates
    into a per-tenant snapshot, restart is terminate + restore. The seat
    registry's records say which seats and snapshots a tenant has.

Dependencies:
    - httpx: HTTP status errors
    - motet.core.tools.portal_http: portal_request so a command portal
      awaits the POST instead of blocking with httpx.Client
    - motet.core.distributed.seats.registry: the seats' records
    - motet.core.distributed.seats.shelf_keys: the shelf key every start of a tenant's seat carries

Usage:
    Set MOTET_LIFECYCLE_BACKEND=firecracker and
    MOTET_LIFECYCLE_FC_BASE_URL=http://<kvm-host>:9400.
    Backend is instantiated via get_lifecycle_backend() in
    ``backends``. Tenant-shelf operations:

    backend = get_lifecycle_backend()
    backend.hibernate_seat("core_fc_acme_1", "acme")                   # a warm tenant version
    backend.start_seat(SeatStart(role="worker", seat_id="core_fc_acme_2", tenant_id="acme"))  # CoW clone

Notes:
    - Every role's start is one ``start_seat``: the role names the shelf
      (``SeatStart.shelf``) and its fields ride ``options``. A blank worker
      start restores from the blank shelf; a claimed seat never returns
      to it (recycle is terminate + fresh blank restore).
    - Every role hibernates the same way, onto its warm snapshot
      (``outcome: hibernated``); a workspace with no managed processes is
      kept without a memory file (``outcome: stopped``, its volume held).
      ``stop_seat`` asks the host to hold a workspace's or tenant Valkey's
      volume (``stopped``) and discards any other seat; a host that does not
      answer ``outcome`` is recorded as a discard.
    - Seat restores block until the guest logs listen-ready, so the
      request timeout is minutes, not seconds.
    - Every start of a tenant's seat carries the seat's shelf key
      (``shelf_key``: its id, the unwrapped key and the wrapped form;
      ``shelf_keys.resolve_for_start``), which the host seals the bucket
      copy of the seat's warm snapshot under; the wrapped form goes onto
      the seat's record. A start whose key cannot be had goes out without
      one. The host never holds a tenant KEK. A workspace's or tenant
      Valkey's start also carries what the platform records of its volume
      (``shelf_keys.VolumeCopy``): the bucket's generations, confirmed and
      pending (``volume_seal_gen``, ``volume_seal_pending``), which the host
      holds the bucket's copy between, and whether the newest copy is that
      host's own (``volume_local``). A start on another host than the one
      with the newest copy is refused (``volume_elsewhere``) until that copy
      is in the bucket or its host is lost; one that is sent records its
      host as the newest copy's (``claim_volume``). A release's ``volume_push``
      makes its generation pending; a host's ``/shelf`` reporting the copy
      sealed at it (``sealed_gen``) confirms it. A release that could not
      push for want of a key is pushed again here under the record's key.
      Forgetting a volume forgets its generations.
    - A host owes the bucket every push it queued until it lands, across
      agent restarts, and keeps no key for it. Each observation answers the
      owed pushes its ``/shelf`` marks due (``shelf_sync.owed``): the seat's
      record sends its key through ``/shelf/push`` (``seat_id`` names it);
      a push no record can key (no record, a seat running again, one on
      another host or naming another version or volume, one with no key
      stored) is dropped there (``/shelf/owed/drop``, with the
      ``submitted_at`` it decided on). A key that does not open now, or an
      answer that did not take the push, is tried again at the host's next
      retry time.
    - A bundle seat is re-minted when its pin changes: the start compares
      the packages disk its registry record names with the one the start
      needs (``remint_bundle_seat_on_new_pin``), and the host refuses to
      answer ``already_running`` for a seat bound to another disk
      (``note=bundle_changed``). Same pin: the seat runs on and reloads.
      A running kept workspace on another bundle disk is released (its
      volume kept) and started on the new one
      (``release_workspace_on_new_image``).
    - Worker and bundle starts carry ``seat_config`` (``motet.core.seat_config``):
      the platform's artifact RAG settings and, with a seat artifact role,
      its artifact store settings with lease credentials; the guest applies
      them on every wake.
    - ``take_back`` records a seat the host runs under a record released
      there, from the host's ``describe`` (never a start), through the
      start's own recording.
    - ``discard_seat`` is one stop then one ``/shelf/forget``; the host keeps
      goldens and refuses to drop a volume a running seat holds, so the stop
      comes first.
    - ``hand_off_tenant_valkey`` is ``/tenant-valkey/handoff``: a tenant
      Valkey moved here, or that slept here when the host rebooted, sleeps
      on this host (its password in the body), or left it; the answer names
      this host's gateway.
    - ``running_link`` asks the host's ``GET /seats/{seat_id}/link`` (the
      agent token, a 5 s bound): a running workspace seat's link with its
      secret, None for anything else or a host that does not answer.
    - Every agent call rides one pooled client (``AGENT_LIMITS``) whose idle
      connections expire after ``AGENT_KEEPALIVE_SECONDS``, below the
      agent's keep-alive (``motet_firecracker.main.KEEP_ALIVE_SECONDS``), so
      a start never goes out on a connection the agent is closing. A call
      that raises is logged with its type, its wrapped cause and the
      traceback (``lifecycle_firecracker_backend_exception``), and its
      result's ``error`` is never empty.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import httpx
import structlog

from motet.core.distributed.seats.backends import (
    OUTCOME_BUSY,
    OUTCOME_DISCARDED,
    OUTCOME_HIBERNATED,
    OUTCOME_STOPPED,
    Capability,
    unsupported,
)
from motet.core.distributed.seats.registry import (
    DEFAULT_HOST_ID,
    HOST_STATE_LOST,
    STATE_HIBERNATED,
    STATE_RUNNING,
    STATE_STARTING,
    TASKIQ_SEAT_ROLES,
    is_released,
)
from motet.core.distributed.seats.roles import (
    BUNDLE,
    DEVICE_BROKER,
    MCP_SERVER,
    MEDIA,
    SeatStart,
    VALKEY,
    VALKEY_DEFAULT_CLASS,
    WORKER,
    WORKSPACE,
    is_fresh_workspace,
    keeps_volume,
    mcp_server_record_fields,
    volume_for,
    workspace_record_fields,
    workspace_size,
)
from motet.core.distributed.seats.registry_hooks import (
    QUIESCE_TIMEOUT_STOPPED,
    QUIESCE_TIMEOUT_TERMINATED,
    SeatRegistryHooks,
)
from motet.core.distributed.seats.shelf_keys import (
    PUSH_PLANNED,
    SHELF_KEY_FIELD,
    VOLUME_ROLES,
    VolumeCopy,
    claim_volume,
    confirm_volume_seal,
    drop_volume_claim,
    forget_volume_seal,
    newest_copy_host,
    note_volume_push,
    resolve_for_start,
    stored_from_wire,
    unclaim_volume,
    volume_copy,
    volume_seal_state,
)
from motet.core.tools.portal_http import portal_request

logger = structlog.get_logger(__name__)

# Webhook path on the host agent (worker lifecycle webhook contract)
LIFECYCLE_PATH = "/lifecycle"
# Seconds to reach the agent at all; every call to a host uses it.
CONNECT_TIMEOUT_SECONDS = 10.0
# Seconds an idle pooled connection to an agent is reused for. It must stay below the agent's own keep-alive
# (``motet_firecracker.main.KEEP_ALIVE_SECONDS``, 5 s): at equal values the agent closes a connection just as a
# start goes out on it, and the start fails with a reset and no answer.
AGENT_KEEPALIVE_SECONDS = 2.0
# The pool every agent call shares (httpx's default sizes; only the keep-alive differs).
AGENT_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=AGENT_KEEPALIVE_SECONDS)
# The host's answer to a start of a running bundle seat that binds another packages disk.
BUNDLE_CHANGED_NOTE = "bundle_changed"
# A start result's wrapped shelf key on its way to the seat's record (never returned to a caller).
SHELF_KEY_RESULT = "_shelf_key_stored"
# Volume seal generations this process has confirmed: an observation every few seconds writes only a change.
_CONFIRMED: Dict[str, int] = {}
# Owed pushes one observation answers at most; the rest wait for the next (every few seconds).
OWED_PER_OBSERVATION = 20


#: A start the host did not run: it had no room, or the call never reached it.
NOTHING_RAN_NOTES = ("no_capacity", "host_unreachable")

#: A start refused because another host (``volume_host``) has the volume's newest copy, not yet in the bucket.
VOLUME_ELSEWHERE = "volume_elsewhere"


class _Claim(NamedTuple):
    """A start's claim of its volume, as ``unclaim_volume`` undoes it."""

    registry: Any
    volume_id: str
    before: VolumeCopy
    claimed: VolumeCopy
    recorded: bool = False  # the start wrote the seat's first record
    stray: bool = False  # the seat was released elsewhere and its newest copy is not here: one found running is an older copy's

    def undo(self, seat_id: str) -> None:
        """The start opened nothing here: the volume's newest copy is where it was, and a seat that never ran has no record."""
        unclaim_volume(self.registry, self.volume_id, self.before, self.claimed)
        if self.recorded:
            self.registry.record_discard(seat_id)


def _owed_sent(answer: Dict[str, Any], kind: str, ident: str) -> bool:
    """Whether a ``/shelf/push`` answer took an owed push: queued now or already, or found in the bucket."""
    job = ident if kind == "version" else f"volume:{ident}"
    if job in (answer.get("queued_now") or []) or f"{kind}:{ident}" in (answer.get("already_queued") or []):
        return True
    if kind == "version":
        return bool(answer.get("pushed"))
    planned = answer.get("volume_push")
    return isinstance(planned, dict) and planned.get("state") in ("unchanged", "superseded")


def _shelf_sync_summary(sync: Any) -> Any:
    """A host's ``shelf_sync`` for its cached observation: the owed pushes as counts, without their list."""
    if not isinstance(sync, dict) or not isinstance(sync.get("owed"), dict):
        return sync
    owed = {k: v for k, v in sync["owed"].items() if k != "entries"}
    return {**sync, "owed": owed}


def _failure_note(exc: BaseException) -> str:
    """What a failed call says about the host.

    ``host_unreachable``: the call never reached the agent (refused, no
    route, connect timeout); nothing happened there, so a fleet may try the
    next host. ``timed_out``: the agent had the request and did not answer
    in time; the start may still finish there, so it must not be tried
    elsewhere and its reservation stays for the reconcile to settle. "" for
    anything else.
    """
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) or isinstance(exc, ConnectionError):
        return "host_unreachable"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timed_out"
    return ""


def _one(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _describe(exc: BaseException) -> str:
    """An exception as one line that is never empty: its type, its text, and the error at the root of its chain.

    httpx's read and write errors carry no text of their own when the peer
    closed or reset the socket (``httpx.ReadError('')`` wrapping httpcore's
    ``ReadError('')``); the root of the chain holds what happened.
    """
    root, seen = exc, {id(exc)}
    while (nxt := root.__cause__ or root.__context__) is not None and id(nxt) not in seen:
        root = nxt
        seen.add(id(nxt))
    return _one(exc) if root is exc else f"{_one(exc)} (from {_one(root)})"


def _grant_settings_into(payload: Dict[str, Any], tenant_id: str = "") -> None:
    """Put the tenant's user grant mode (always, ``off`` included) and, when grants are on, the public keys in a start request.

    A seat restored from a snapshot keeps the environment it was cut with, so
    the mode goes on every wake: a switch back to ``off`` must reach it too.
    """
    from motet.core.security.user_grant_dispatch import seat_grant_settings

    mode, jwks = seat_grant_settings(tenant_id)
    payload["grant_mode"] = mode
    if jwks is not None:
        payload["grant_jwks"] = jwks


def _seat_config_into(payload: Dict[str, Any]) -> None:
    """Put the platform's seat settings (``motet.core.seat_config``) in a worker or bundle seat's start request.

    Settings the start already carries for this seat alone (a bundle seat's
    ``bundle_process_memory_mib``) are kept over the platform's.
    """
    from motet.core.seat_config import seat_config

    held = payload.get("seat_config")
    own: Dict[str, Any] = held if isinstance(held, dict) else {}
    try:
        payload["seat_config"] = {**seat_config(), **own}
    except Exception as exc:
        # A seat that starts without them runs with its golden's settings: RAG off, no artifact credentials.
        logger.error("seat_config_unavailable", error=str(exc), error_type=type(exc).__name__)


def held_bundle_disk(record: Any) -> str:
    """The packages disk a bundle seat's registry record says it was started on ("" when it names none)."""
    if record is None:
        return ""
    fields = getattr(record, "fields", None) or {}
    held = str(fields.get("bundle_disk") or "").strip()
    if not held and fields.get("image_ref"):
        from motet.core.bundles.hosting import bundle_packages_disk_name

        held = bundle_packages_disk_name(str(fields.get("image_ref") or ""))
    return held


def remint_bundle_seat_on_new_pin(
    backend: Any, seat_id: str, tenant_id: str, disk: str, *, host_id: str = "", size_class: str = "",
) -> Optional[Dict[str, Any]]:
    """Re-mint the bundle seat when its record (running, starting or released) names another packages disk than ``disk``, or another size class than ``size_class``.

    None when there is nothing to re-mint: no record, or the same disk and
    class (a code-only release keeps its seat and reloads in place; a record
    or a start that names no class is the same class). Otherwise the answer
    of ``remint_bundle_seat``: an organization that changes a package's
    class gets its seat started from that class's golden, as a new pin does. Reading the record is one registry
    read; a read that fails re-mints nothing and the host's own check
    (``bundle_changed``) still stands. With ``host_id`` (one host's
    backend) a record on another host is left to the fleet, which
    re-mints before it places the start.
    """
    if not disk:
        return None
    try:
        record = backend._registry().get(seat_id)
    except Exception as exc:
        logger.warning("bundle_seat_pin_check_unreadable", seat_id=seat_id, tenant_id=tenant_id, error=str(exc))
        return None
    held = held_bundle_disk(record)
    held_class = str(getattr(record, "size_class", "") or "") if record is not None else ""
    new_disk = bool(held) and held != disk
    new_class = bool(held_class) and bool(size_class) and held_class != size_class
    if not new_disk and not new_class:
        return None
    if host_id and record.host_id and host_id not in (record.host_id, record.snapshot_host):
        logger.warning("bundle_seat_pin_changed_elsewhere", seat_id=seat_id, record_host=record.host_id, host_id=host_id)
        return None
    if new_disk:
        return remint_bundle_seat(backend, seat_id, tenant_id, held=held, wanted=disk, reason="image_changed",
                                  state=str(getattr(record, "state", "") or ""))
    return remint_bundle_seat(backend, seat_id, tenant_id, held=held_class, wanted=size_class, reason="class_changed",
                              state=str(getattr(record, "state", "") or ""))


def remint_bundle_seat(
    backend: Any, seat_id: str, tenant_id: str, *, held: str, wanted: str, reason: str, state: str = "",
) -> Dict[str, Any]:
    """Take a bundle seat off its old pin so the next start mints it fresh on ``wanted``.

    What a Docker bundle seat on another image gets (its pair removed,
    running or released): the seat is terminated where it runs (a released one
    has nothing to stop), the warm snapshot its record names leaves the
    shelf, and its record and lease go (``discard_seat``). Its calls
    in flight end with it: what it was delivered and never finished is
    failed at once ("worker lost") so no caller waits out its timeout,
    while what it was never delivered stays on its stream for the new seat,
    which keeps the id. Its roster row goes too, so the ensure that follows
    waits for the new seat rather than reading the old one's row.

    Returns ``{"success": True, "reminted": reason, ...}``, or the failure
    the start answers with when the seat could not be stopped.
    """
    logger.info("bundle_seat_pin_changed_reminting", seat_id=seat_id, tenant_id=tenant_id, held=held, wanted=wanted,
                reason=reason, state=state)
    retired = backend.discard_seat(seat_id)
    if not retired.get("success"):
        error = str(retired.get("error") or "stop failed")
        logger.error("bundle_seat_remint_failed", seat_id=seat_id, tenant_id=tenant_id, held=held, wanted=wanted,
                     error=error)
        return {"success": False, "method": "firecracker", "note": "remint_failed",
                "error": f"bundle seat {seat_id} runs packages disk {held}, not {wanted}, and could not be stopped: {error}"}
    stop = retired.get("stop") if isinstance(retired.get("stop"), dict) else {}
    was_running = stop.get("note") != "not_running"
    if was_running:
        from motet.core.distributed.seats.registry_hooks import _fail_lost_commands

        _fail_lost_commands([seat_id], delivered_only=True)
    try:
        from motet.core.distributed.worker_readiness import get_readiness_service

        get_readiness_service().remove_worker(seat_id)
    except Exception as exc:
        # The ensure would read the old row as the new seat's: say so loudly.
        logger.error("bundle_seat_remint_row_not_retired", seat_id=seat_id, error=str(exc), exc_info=True)
    return {"success": True, "reminted": reason, "held": held, "wanted": wanted, "was_running": was_running,
            "snapshot_id": retired.get("snapshot_id") or "", "snapshot_forgotten": bool(retired.get("snapshot_forgotten"))}


def release_workspace_on_new_image(
    backend: Any, seat_id: str, tenant_id: str, disk: str, *, host_id: str = "",
) -> Optional[Dict[str, Any]]:
    """Release a kept workspace that runs on another bundle disk than ``disk``, keeping its volume.

    A republish or a new install pins a new exec image, and the host binds
    a workspace's disk only when it starts it: a running seat would serve
    the next call from the old image. Released (``hibernate_seat``: a
    workspace with no managed processes is stopped), the start that follows
    restores the stack's golden with the same volume on the new disk, so
    ``/scratch`` stays. None when there is nothing to release: no record, a
    fresh workspace, one not running, or the same disk. With ``host_id``
    (one host's backend) a record on another host is left to its own
    backend. Otherwise ``{"success": ..., "released": "image_changed", ...}``.
    """
    if not disk:
        return None
    try:
        record = backend._registry().get(seat_id)
    except Exception as exc:
        logger.warning("workspace_image_check_unreadable", seat_id=seat_id, tenant_id=tenant_id, error=str(exc))
        return None
    if record is None or is_fresh_workspace(record) or record.state not in (STATE_RUNNING, STATE_STARTING):
        return None
    held = str((record.fields or {}).get("bundle_disk") or "")
    if not held or held == disk:
        return None
    if host_id and record.host_id and host_id != record.host_id:
        logger.warning("workspace_image_changed_elsewhere", seat_id=seat_id, record_host=record.host_id, host_id=host_id)
        return None
    logger.info("workspace_image_changed_releasing", seat_id=seat_id, tenant_id=tenant_id, held=held, wanted=disk)
    answer = backend.hibernate_seat(seat_id, tenant_id)
    if not answer.get("success"):
        error = str(answer.get("error") or answer.get("note") or "release failed")
        logger.error("workspace_image_release_failed", seat_id=seat_id, tenant_id=tenant_id, held=held, wanted=disk,
                     error=error)
        return {"success": False, "method": "firecracker", "note": "release_failed",
                "error": f"workspace {seat_id} runs bundle disk {held}, not {disk}, and could not be released: {error}"}
    return {"success": True, "released": "image_changed", "held": held, "wanted": disk}


def stop_mcp_server_on_another_disk(
    backend: Any, seat_id: str, tenant_id: str, disk: str, *, host_id: str = "",
) -> Optional[Dict[str, Any]]:
    """Stop a running MCP server seat whose server is not the one ``disk`` names.

    The host binds a version's disk only when it starts a seat, and a seat
    runs one version's server. A start naming another (a new version of the
    same instance) is preceded by a stop, and restores the golden on the
    new disk. None when
    nothing runs there or it runs the same server; with ``host_id`` a record
    on another host is left to its own backend.
    """
    try:
        record = backend._registry().get(seat_id)
    except Exception as exc:
        logger.warning("mcp_server_disk_check_unreadable", seat_id=seat_id, tenant_id=tenant_id, error=str(exc))
        return None
    if record is None or record.state not in (STATE_RUNNING, STATE_STARTING):
        return None
    held = str((record.fields or {}).get("bundle_disk") or "")
    if held == (disk or ""):
        return None
    if host_id and record.host_id and host_id != record.host_id:
        logger.warning("mcp_server_disk_changed_elsewhere", seat_id=seat_id, record_host=record.host_id, host_id=host_id)
        return None
    logger.info("mcp_server_disk_changed_stopping", seat_id=seat_id, tenant_id=tenant_id, held=held or "-",
                wanted=disk or "-")
    answer = backend.stop_seat(seat_id)
    if not answer.get("success"):
        error = str(answer.get("error") or answer.get("note") or "stop failed")
        logger.error("mcp_server_disk_stop_failed", seat_id=seat_id, tenant_id=tenant_id, held=held, wanted=disk,
                     error=error)
        return {"success": False, "method": "firecracker", "note": "stop_failed",
                "error": f"MCP server seat {seat_id} runs disk {held or 'none'}, not {disk or 'none'}, and could not "
                         f"be stopped: {error}"}
    return {"success": True, "stopped": "disk_changed", "held": held, "wanted": disk}


#: The record's fields for the gateway a tenant Valkey is reached through.
GATEWAY_FIELDS = ("gateway_host", "gateway_port", "gateway_db")


def gateway_fields(gateway: Dict[str, Any]) -> Dict[str, str]:
    """A host's answer of where its gateway listens (``host``, ``port``, ``db``), as a Valkey's record keeps it."""
    return dict(zip(GATEWAY_FIELDS, (str(gateway.get("host") or ""), str(gateway.get("port") or ""), str(gateway.get("db") or 0))))


def _service_fields(result: Dict[str, Any]) -> Dict[str, str]:
    """A seat's service addresses from a host's start answer, as its record keeps them; {} when it has none."""
    service = result.get("service") or {}
    if not service:
        return {}
    return {"service_host": str(service.get("host") or ""), "service_port": str(service.get("port") or ""),
            **gateway_fields(service.get("gateway") or {})}


class FirecrackerSeatBackend(SeatRegistryHooks):
    """
    Lifecycle backend that delegates to the Firecracker host agent.
    POST body: { worker_id, action, ... }. Response: { success, method?,
    error?, note?, snapshot_id?, slot?, shelf? }.
    """

    def __init__(self, base_url: str, timeout_seconds: int = 300, token: str = ""):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        # Bearer token the host agent requires off-loopback (MOTET_FC_HOST_TOKEN).
        self.token = (token or "").strip()
        self._url = (
            self.base_url
            if self.base_url.endswith(LIFECYCLE_PATH)
            else f"{self.base_url}{LIFECYCLE_PATH}"
        )
        # The seat registry keys this host by id (ADR-0154 §4); one Firecracker host today.
        self.registry_host_id = (os.environ.get("MOTET_FC_HOST_ID") or DEFAULT_HOST_ID).strip()
        self.registry_agent_url = self.base_url

    # --- the agent's wire ---

    def _agent(self, method: str, path: str, *, timeout: float, json: Optional[Dict[str, Any]] = None) -> Any:
        """One call to the host agent: its bearer token, and a connect bounded by CONNECT_TIMEOUT_SECONDS.

        ``timeout`` bounds the whole call (a start may take minutes); a host
        that is gone fails at the connect, so the fleet moves on quickly.
        Agent calls share one pool whose idle connections expire before the
        agent closes them (``AGENT_LIMITS``).
        """
        headers = {"Content-Type": "application/json"} if json is not None else {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        url = self._url if path == LIFECYCLE_PATH else self._url[: -len(LIFECYCLE_PATH)] + path
        kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(float(timeout), connect=CONNECT_TIMEOUT_SECONDS), "headers": headers,
                                  "limits": AGENT_LIMITS}
        if json is not None:
            kwargs["json"] = json
        return portal_request(method, url, **kwargs)

    # --- SeatBackend protocol ---

    capabilities = frozenset({Capability.HIBERNATE, Capability.HOST_OBSERVATION, Capability.SEAT_LOGS, Capability.BUNDLE_DISK,
                              Capability.VALKEY_SLEEP})

    def seat_capabilities(self, seat_id: str) -> frozenset:
        """One host: what it provides is what every seat on it gets."""
        return self.capabilities

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        """Restore (or CoW-clone) one seat from its role's shelf: the tenant's warm version when current, else the golden.

        The role decides the shelf and the fields the host gets
        (``SeatStart``); the seat wakes already claimed where its shelf is
        the tenant's, so no second claim or bundle reload follows.
        ``snapshot_hint`` names the version the registry knows; a host that
        lacks it pulls it from the bucket, and one that cannot have it
        resolves the alias as usual. Worker and bundle starts carry
        ``seat_config``; every leased role's start carries its lease.
        """
        starts = {
            WORKER.name: self._start_worker, BUNDLE.name: self._start_bundle, MEDIA.name: self._start_side,
            DEVICE_BROKER.name: self._start_side,
            MCP_SERVER.name: self._start_mcp_server, WORKSPACE.name: self._start_workspace,
            VALKEY.name: self._start_valkey,
        }
        starter = starts.get(start.role)
        if starter is None:
            return {"success": False, "error": f"this backend starts no {start.role!r} seat", "seat_id": start.seat_id}
        result = starter(start)
        result.pop(SHELF_KEY_RESULT, None)
        if result.get("success") and not result.get("shelf"):
            result["shelf"] = start.shelf
        return result

    def _settle_release(self, seat_id: str, result: Dict[str, Any], outcome: str, *,
                        snapshot_id: Optional[str] = None, fields: Optional[Dict[str, str]] = None) -> Tuple[str, List[str]]:
        """Record a release (``SeatRegistryHooks``), then what its volume push is (``volume_push``)."""
        settled = super()._settle_release(seat_id, result, outcome, snapshot_id=snapshot_id, fields=fields)
        self._record_volume_push(seat_id, result)
        return settled

    def _record_volume_push(self, seat_id: str, result: Dict[str, Any]) -> None:
        """Keep the generation a released volume's push goes up at; push one the host could not seal (no key) here.

        A seat that ran without a key (adopted across an agent restart, or
        started during a KEK outage) pushed nothing: its bucket copy lacks
        the run's writes, so it is pushed now under the record's key.
        """
        push = result.get("volume_push")
        if not isinstance(push, dict):
            return
        try:
            registry = self._registry()
            record = registry.get(seat_id)
            if record is None:
                return
            state, gen = str(push.get("state") or ""), int(push.get("gen") or 0)
            volume_id = str(push.get("volume_id") or volume_for(record))
            if state in PUSH_PLANNED and gen > 0:
                note_volume_push(registry, volume_id, state, gen, seat_id=seat_id, host_id=self.registry_host_id)
                return
            if state != "no_key":
                return
            answer = self.push_snapshot("", volume_id=volume_id, record=record)
            found = answer.get("volume_push")
            again: Dict[str, Any] = found if isinstance(found, dict) else {}
            if not answer.get("success") or again.get("state") not in PUSH_PLANNED:
                logger.error("shelf_volume_push_no_key", seat_id=seat_id, volume_id=volume_id,
                             note=answer.get("note") or again.get("state"), error=answer.get("error"))
        except Exception as exc:
            logger.error("shelf_volume_push_record_failed", seat_id=seat_id, error=str(exc), error_type=type(exc).__name__)

    def _registry_start(self, seat_id: str, result: Dict[str, Any], *, role: str, tenant_id: str = "",
                        snapshot_id: Optional[str] = None, **fields: Any) -> None:
        """Record the start (``SeatRegistryHooks``), with the shelf key it carried on the seat's record."""
        stored = str(result.pop(SHELF_KEY_RESULT, "") or "")
        if stored and result.get("success"):
            fields["fields"] = {**dict(fields.get("fields") or {}), SHELF_KEY_FIELD: stored}
        super()._registry_start(seat_id, result, role=role, tenant_id=tenant_id, snapshot_id=snapshot_id, **fields)
        if stored and result.get("success") and result.get("note") == "already_running":
            # A running seat keeps its record: the key it was just given goes onto it.
            try:
                self._registry().set_shelf_key(seat_id, stored)
            except Exception as exc:
                logger.warning("seat_registry_shelf_key_failed", seat_id=seat_id, error=str(exc))

    def _start_worker(self, start: SeatStart) -> Dict[str, Any]:
        """A blank (claim-ready in seconds, never routable) or the tenant's warm version.

        For a blank, ``tenant_id`` is who it is woken for
        (``ensure_tenant_seat``): recorded in the seat registry and sent to
        the host, which scopes the seat's fabric to that tenant's seats. The
        blank golden itself has no tenant. For the tenant shelf the host
        resolves ``tenant-{id}`` to its newest version: a handle naming a
        snapshot that is gone would otherwise be refused outright and wedge
        the tenant, as it did on dev-ec2.
        """
        payload: Dict[str, Any] = {"seat_id": start.seat_id, "action": "start", "shelf": start.shelf}
        if start.tenant_id:
            payload["tenant_id"] = start.tenant_id
        if int(start.cpu_weight or 0) > 0:
            payload["cpu_weight"] = int(start.cpu_weight)
        if int(start.concurrency or 0) > 0:
            # The blank is woken for a tenant (ensure_tenant_seat): its slots are that tenant's.
            payload["concurrency"] = int(start.concurrency)
        if start.snapshot_hint and not start.blank:
            payload["snapshot_hint"] = start.snapshot_hint
        result = self._leased_start(payload, start.seat_id, role=WORKER.name, tenant_id=start.tenant_id)
        self._registry_start(start.seat_id, result, role=WORKER.name, tenant_id=start.tenant_id, slots=start.concurrency)
        return result

    def _start_bundle(self, start: SeatStart) -> Dict[str, Any]:
        """A tenant's seat for one hosted bundle: its warm snapshot when current, else the bundle golden.

        The host binds the bundle's packages disk (the worker image's
        /opt/bundle, exported at publish) and the wake payload names the
        bundle, tenant and disk. A seat on the same pin is answered as it
        runs (a code-only release reloads it in place). A seat on another
        pin, running or released, is re-minted (``remint_bundle_seat_on_new_pin``):
        stopped, its warm snapshot dropped and its record retired, then
        started from the golden on the new disk under a fresh lease. The
        host refuses to answer for a running seat bound to another disk
        (``note=bundle_changed``) even when the record says otherwise, and
        that answer re-mints it the same way.
        """
        from motet.core.bundles.hosting import bundle_packages_disk_name

        from motet.core.distributed.seats.roles import bundle_process_memory_mib

        seat_id, tenant_id = start.seat_id, start.tenant_id
        bundle_id, image_ref = str(start.option("bundle_id")), str(start.option("image_ref"))
        size_class = str(start.option("size_class") or "")
        disk = bundle_packages_disk_name(image_ref)
        fields = {"bundle_id": bundle_id, "image_ref": image_ref, "bundle_disk": disk,
                  "namespace": str(start.option("namespace") or "")}
        reminted = remint_bundle_seat_on_new_pin(self, seat_id, tenant_id, disk, host_id=self.registry_host_id,
                                                 size_class=size_class)
        if reminted is not None and not reminted.get("success"):
            return reminted
        payload: Dict[str, Any] = {
            "seat_id": seat_id,
            "action": "start",
            "shelf": start.shelf,
            "tenant_id": tenant_id,
            "instance_key": seat_id,
            "bundle": disk,
            "bundle_id": bundle_id,
            # The bundle process gets its class's memory less the runtime's reserve.
            "seat_config": {"bundle_process_memory_mib": bundle_process_memory_mib(size_class)},
        }
        if size_class:
            payload["size_class"] = size_class
        if int(start.concurrency or 0) > 0:
            payload["concurrency"] = int(start.concurrency)
        # A hinted version of a re-minted seat bound the old disk.
        if start.snapshot_hint and reminted is None:
            payload["snapshot_hint"] = start.snapshot_hint
        result = self._leased_start(payload, seat_id, role=BUNDLE.name, tenant_id=tenant_id, fields=fields)
        if not result.get("success") and result.get("note") == BUNDLE_CHANGED_NOTE:
            # The host runs the seat on another disk than its record names
            # (or the record is gone): re-mint it here, where it runs.
            reminted = remint_bundle_seat(
                self, seat_id, tenant_id, held=str(result.get("bundle") or ""), wanted=disk, reason="host_disk_changed",
            )
            if not reminted.get("success"):
                return reminted
            payload.pop("vault_lease", None)
            payload.pop("snapshot_hint", None)
            result = self._leased_start(payload, seat_id, role=BUNDLE.name, tenant_id=tenant_id, fields=fields)
        self._registry_start(seat_id, result, role=BUNDLE.name, tenant_id=tenant_id, slots=start.concurrency,
                             instance_key=seat_id, fields=fields)
        if reminted is not None and result.get("success"):
            result["reminted"] = str(reminted.get("reminted") or "image_changed")
        return result

    def _start_side(self, start: SeatStart) -> Dict[str, Any]:
        """A media or device broker seat on its role's shelf, keyed by its seat id: its warm snapshot when current, else the role's golden.

        The wake payload names the worker kind and the tenant, so the seat
        serves only its component; the host adds its device relays for a
        broker. ``concurrency`` is how many media jobs a media seat runs.
        """
        payload: Dict[str, Any] = {
            "seat_id": start.seat_id,
            "action": "start",
            "shelf": start.shelf,
            "tenant_id": start.tenant_id,
            "instance_key": start.seat_id,
        }
        if int(start.concurrency or 0) > 0:
            payload["concurrency"] = int(start.concurrency)
        if start.snapshot_hint:
            payload["snapshot_hint"] = start.snapshot_hint
        result = self._leased_start(payload, start.seat_id, role=start.role, tenant_id=start.tenant_id)
        self._registry_start(start.seat_id, result, role=start.role, tenant_id=start.tenant_id, slots=start.concurrency,
                             instance_key=start.seat_id)
        return result

    def _start_mcp_server(self, start: SeatStart) -> Dict[str, Any]:
        """An MCP server seat for one MCP instance: its warm snapshot when current, else the service's golden.

        The seat serves its own stream link: the result's ``link`` carries
        this life's secret, from which the link's key is derived, and the
        start carries a lease the gateway alone accepts.
        ``snapshot_id`` says whether the server survived (a warm
        ``mcp-server-{service}-i-…`` snapshot) or must be started (the
        golden). ``bundle_disk`` (with ``size_class``)
        names an mcp bundle version's server: the host restores the generic
        golden of that class and binds the disk; a running seat on another
        server is stopped first (``stop_mcp_server_on_another_disk``).
        """
        service_id, instance_key = str(start.option("service_id")), str(start.option("instance_key"))
        disk = str(start.option("bundle_disk") or "")
        stopped = stop_mcp_server_on_another_disk(self, start.seat_id, start.tenant_id, disk,
                                                  host_id=self.registry_host_id)
        if stopped is not None and not stopped.get("success"):
            return stopped
        payload: Dict[str, Any] = {
            "seat_id": start.seat_id,
            "action": "start",
            "shelf": start.shelf,
            "service_id": service_id,
            "instance_key": instance_key,
            "tenant_id": start.tenant_id,
            # The seat reads its own link's streams through the gateway, as itself.
            "stream_link": True,
        }
        if disk:
            payload["bundle"] = disk
            payload["size_class"] = str(start.option("size_class") or "")
        if start.snapshot_hint and stopped is None:
            payload["snapshot_hint"] = start.snapshot_hint
        # A lease the gateway alone accepts. A seat this host runs under a live one keeps it.
        lease = self._stream_link_lease(start, disk)
        if lease:
            payload["vault_lease"] = lease
        result = self._request(payload)
        if ("vault_lease" not in payload and not result.get("success")
                and result.get("note") not in ("host_unreachable", "timed_out")):
            # The record said this host runs the seat under a live lease, and the host does not
            # (the seat died): the record was stale. It is retired and the start made once more
            # with a fresh lease.
            logger.info("seat_lease_stale_running_record", seat_id=start.seat_id, error=result.get("error"))
            self._registry().record_discard(start.seat_id)
            fresh = self._stream_link_lease(start, disk)
            if fresh:
                payload["vault_lease"] = fresh
                result = self._request(payload)
        self._registry_start(
            start.seat_id, result, role=MCP_SERVER.name, tenant_id=start.tenant_id,
            # No seat owns it: the workers that call it share it.
            service_id=service_id, instance_key=instance_key,
            # The version disk the seat runs, which the next start compares, and the service's warm.
            fields=mcp_server_record_fields(start, disk),
        )
        return result

    def _stream_link_lease(self, start: SeatStart, disk: str) -> str:
        """A fresh lease for an MCP server seat's start; "" when this host runs the seat under a live one.

        A reserve drops the lease a running seat reads its streams with, so
        a second worker's ensure of a seat that runs (the host answers
        ``already_running``) reserves nothing.
        """
        registry = self._registry()
        existing = registry.get(start.seat_id)
        if (
            existing is not None
            and existing.state == STATE_RUNNING
            and existing.host_id == self.registry_host_id
            and existing.lease_hash
            and existing.lease_hard_expires_at > time.time()
        ):
            return ""
        registry.reserve(start.seat_id, role=MCP_SERVER.name, tenant_id=start.tenant_id,
                         host_id=self._registry_host(registry).host_id, fields=mcp_server_record_fields(start, disk))
        return str(registry.issue_lease(start.seat_id))

    def _start_workspace(self, start: SeatStart) -> Dict[str, Any]:
        """A workspace seat with its volume: the workspace's warm snapshot when current, else its size class's golden.

        ``size_class`` (``roles.workspace_size``) names the golden the host
        restores, ``workspace.{class}``, cut against a volume of the class's
        size; a volume made at another size is resized first. The host pairs RAM and disk itself (a warm snapshot restores only
        with the volume it was taken with); the answer's ``link`` is where
        the owning worker seat's client connects and ``volume_id`` the
        disk it bound. ``bundle_disk`` is the bundle exec image's squashfs
        the seat's calls run in; the host binds it at start, so a running
        seat on another disk is released first
        (``release_workspace_on_new_image``) and starts again on this one.
        """
        image_stack, volume_id = str(start.option("image_stack")), str(start.option("volume_id"))
        workspace_key = str(start.option("workspace_key"))
        disk = str(start.option("bundle_disk") or "")
        released = release_workspace_on_new_image(self, start.seat_id, start.tenant_id, disk,
                                                  host_id=self.registry_host_id)
        if released is not None and not released.get("success"):
            return released
        payload: Dict[str, Any] = {
            "seat_id": start.seat_id,
            "action": "start",
            "shelf": start.shelf,
            "service_id": image_stack,
            "instance_key": workspace_key,
            "tenant_id": start.tenant_id,
            "volume_id": volume_id,
            "bundle": disk,
            # A fresh workspace's volume is blank and exists nowhere else: the host never asks the bucket for it.
            "fresh_volume": bool(start.option("call_id")),
            # The host restores the class's workspace golden, cut against a volume of the class's size.
            "size_class": workspace_size(start.options).size_class.name,
        }
        if start.snapshot_hint and released is None:
            payload["snapshot_hint"] = start.snapshot_hint
        # The owner is the worker seat dispatching into the workspace.
        record: Dict[str, Any] = {"role": WORKSPACE.name, "owner": str(start.option("owner_seat_id")), "service_id": image_stack,
                                  "instance_key": workspace_key, "fields": workspace_record_fields(start.options)}
        result = self._request(payload, first=record)
        if released is not None and result.get("success"):
            result["reminted"] = "image_changed"
        self._registry_start(start.seat_id, result, tenant_id=start.tenant_id, **record)
        return result

    def _start_valkey(self, start: SeatStart) -> Dict[str, Any]:
        """A tenant's Valkey with its volume: its warm snapshot when current, else its class's golden (``valkey.{class}``).

        The password rides this start to the guest's wake and nowhere else;
        the record keeps the volume, the class and ``service``: the address
        on the host's slot network its gateway reaches the Valkey at, and
        ``gateway``: that gateway, where the platform's processes reach it.
        """
        size_class = str(start.option("size_class") or VALKEY_DEFAULT_CLASS)
        payload: Dict[str, Any] = {
            "seat_id": start.seat_id, "action": "start", "shelf": start.shelf, "tenant_id": start.tenant_id,
            "volume_id": str(start.option("volume_id")), "size_class": size_class,
            "valkey_password": str(start.option("valkey_password")),
        }
        if start.option("fresh_volume"):
            # Blank and never pulled from the bucket; a warm version names its own volume, so it starts from the golden.
            payload["fresh_volume"] = True
        elif start.snapshot_hint:
            payload["snapshot_hint"] = start.snapshot_hint
        fields = {"volume_id": payload["volume_id"], "size_class": size_class}
        result = self._request(payload, first={"role": VALKEY.name, "fields": fields})
        self._registry_start(start.seat_id, result, role=VALKEY.name, tenant_id=start.tenant_id,
                             fields={**fields, **_service_fields(result)})
        return result

    def hibernate_seat(
        self, seat_id: str, tenant_id: str, *, force: bool = False, quiesce_wait_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Quiesce a seat onto its warm snapshot and record it; ``outcome`` says what the host kept.

        A worker writes the tenant's version, a side seat, an
        MCP server seat or a workspace its own; the host records a
        workspace's volume on it. A workspace with no managed processes is
        kept without a memory file (``stopped``: the host answers
        ``workspace_terminated``), and so is a workspace or tenant Valkey
        whose guest never quiesced (``quiesce_timeout_stopped``: its volume
        is kept, its memory is not). A tenant Valkey its gateway's clients
        still use answers ``front_busy`` (``busy``) and keeps running and
        recorded, unless ``force``. ``quiesce_wait_seconds`` shortens the
        host's wait for the guest to quiesce.
        """
        payload: Dict[str, Any] = {"seat_id": seat_id, "action": "stop", "hibernate": True, "tenant_id": tenant_id}
        if force:
            payload["force_front"] = True
        if quiesce_wait_seconds is not None:
            payload["quiesce_wait_seconds"] = float(quiesce_wait_seconds)
        result = self._request(payload)
        if result.get("note") == "front_busy":
            return {**result, "outcome": OUTCOME_BUSY}
        if not result.get("success") and result.get("note") != QUIESCE_TIMEOUT_TERMINATED:
            # Nothing happened to the seat: it still runs, so the answer names no outcome.
            return {key: value for key, value in result.items() if key != "outcome"}
        if result.get("note") == QUIESCE_TIMEOUT_STOPPED:
            # The guest never quiesced; the host ended the seat and kept its volume, so its record stays stopped.
            logger.error("fc_seat_quiesce_timeout_volume_kept", seat_id=seat_id, tenant_id=tenant_id,
                         volume_id=result.get("volume_id"), error=result.get("error"))
        return {**result, "outcome": self._record_hibernate(seat_id, result)}

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        """End a seat's compute: a workspace or tenant Valkey keeps its volume (``stopped``), any other seat is discarded.

        Hibernation is ``hibernate_seat``. The host holds the volume only when
        it answers ``outcome: stopped``; a host that does not is recorded as a
        discard (its volume goes with the gc). Seats a discarded one owned
        are discarded with it: they hold what it handed them under its lease.
        """
        record = self._record(seat_id)
        keeps = keeps_volume(record)
        payload: Dict[str, Any] = {"seat_id": seat_id, "action": "stop", "timeout_seconds": timeout_seconds}
        if keeps:
            payload["keep_volume"] = True
        if force:
            payload["force_front"] = True
        result = self._request(payload)
        if not result.get("success"):
            return result
        outcome = OUTCOME_STOPPED if keeps and result.get("outcome") == OUTCOME_STOPPED else OUTCOME_DISCARDED
        outcome, owned_seats = self._settle_release(seat_id, result, outcome)
        for owned in owned_seats:
            logger.info("fc_seat_cascade_stop", owner=seat_id, seat_id=owned)
            self.stop_seat(owned, timeout_seconds)
        return {**result, "outcome": outcome}

    def stop_stray(self, seat_id: str, timeout_seconds: int = 30, *, keep_volume: bool = False) -> Dict[str, Any]:
        """Stop a seat this host runs that no record of this host names, and write nothing to the registry.

        The fleet's reconcile calls it for a role that keeps no state of its
        own, and the fence for such a seat a returning lost host runs that no
        running record names. ``stop_seat`` would settle the stop on the seat's
        record, and a record under this id (a version rebuilt as hibernated,
        a replacement on another host) is not this VM's: it must stay as it
        is. ``keep_volume``: the host holds the seat's named volume and
        queues its push (``outcome: stopped`` with ``volume_push``), as for
        a recorded stop that keeps it.
        """
        payload: Dict[str, Any] = {"seat_id": seat_id, "action": "stop", "timeout_seconds": timeout_seconds}
        if keep_volume:
            payload["keep_volume"] = True
        return self._request(payload)

    def take_back(self, record: Any) -> Dict[str, Any]:
        """Record a seat this host still runs under a record released here (a start whose answer went unrecorded).

        The host's ``describe`` answers as a start of a running seat would
        (``already_running``, its link and service) and never starts one, so
        a seat that stopped since answers ``not_running`` and nothing is
        recorded. The answer goes through the start's own recording
        (``_registry_start``), which takes a record released on this host
        back as running: the seat's idle release then hibernates it, memory
        matched to its volume, and uploads the volume.
        """
        result = self._request({"seat_id": record.seat_id, "action": "describe"})
        if result.get("success"):
            if volume_for(record):
                claim_volume(self._registry(), volume_for(record), self.registry_host_id, record)  # it writes here
            self._registry_start(record.seat_id, result, role=record.role, tenant_id=record.tenant_id,
                                 owner=record.owner, service_id=record.service_id, instance_key=record.instance_key,
                                 size_class=record.size_class or str((record.fields or {}).get("size_class") or ""),
                                 fields={**(record.fields or {}), **_service_fields(result)})
        return result

    def restart_seat(self, seat_id: str) -> Dict[str, Any]:
        """Terminate and restore the seat from its own shelf entry."""
        return self._request({"seat_id": seat_id, "action": "restart"})

    def discard_seat(self, seat_id: str, volume_id: str = "", *, keep_volume_history: bool = False) -> Dict[str, Any]:
        """Stop a seat, then forget every snapshot of it and its volume; the record goes (``discarded``).

        Two steps because the host refuses to forget a volume a running seat
        holds. The host never forgets a golden, so a seat that started from
        one drops only its volume. The volume is the record's
        (``volume_for``) unless ``volume_id`` names it. When the volume is
        not forgotten the record stays so a later discard can finish.

        ``keep_volume_history`` forgets the snapshots only: the volume's
        bucket copy and its seal's generation stay for the next push of a
        seat started on a blank volume (``fresh_volume``), which goes up at
        the next generation and replaces the copy. Deleting the copy instead
        is queued behind the host's uploads, so a start before the delete
        would pull it, and a delete after another host's push would remove
        the newer copy. The local file is left to the host's shelf gc.
        """
        snapshot_id = ""
        fresh = False
        try:
            record = self._registry().get(seat_id)
            snapshot_id = str(getattr(record, "snapshot_id", "") or "")
            fresh = record is not None and is_fresh_workspace(record)
            volume_id = volume_id or volume_for(record)
        except Exception as e:
            logger.warning("fc_seat_record_unreadable", seat_id=seat_id, error=str(e))
        result = self._request({"seat_id": seat_id, "action": "stop", "timeout_seconds": 30})
        if not result.get("success"):
            return {"success": False, "error": str(result.get("error") or result.get("note") or "stop failed"),
                    "stop": result}
        forgotten: Dict[str, Any] = {"success": True, "note": "no_snapshot"}
        if keep_volume_history:
            volume_id = ""
        if snapshot_id or volume_id:
            forgotten = self.forget_snapshot(snapshot_id, volume_id=volume_id, fresh_volume=fresh)
            if not forgotten.get("success"):
                logger.warning("fc_seat_snapshot_not_forgotten", seat_id=seat_id, snapshot_id=snapshot_id,
                               volume_id=volume_id, error=forgotten.get("error"))
        if volume_id and forgotten.get("success") and forgotten.get("volume_deleted"):
            # A volume gone with its bucket copy: a new volume of this id starts with no generation.
            try:
                forget_volume_seal(self._registry(), volume_id)
                _CONFIRMED.pop(volume_id, None)
            except Exception as exc:
                logger.warning("volume_seal_forget_failed", volume_id=volume_id, error=str(exc))
        if volume_id and not forgotten.get("success"):
            # The volume is still on the host: keep the record (on its snapshot, else stopped) for the next discard.
            kept = OUTCOME_HIBERNATED if snapshot_id else OUTCOME_STOPPED
            self._record_outcome(seat_id, {"success": True}, kept, snapshot_id=snapshot_id or None)
            return {"success": False, "error": str(forgotten.get("error") or "forget failed"), "stop": result}
        # Discarded whether it ran or was released: the record and its lease go.
        self._record_outcome(seat_id, {"success": True}, OUTCOME_DISCARDED)
        note = str(forgotten.get("note") or "")
        dropped = bool(forgotten.get("success")) and not note
        logger.info("fc_seat_discarded", seat_id=seat_id, snapshot_id=snapshot_id, snapshot_forgotten=dropped,
                    snapshot_note=note, volume_id=volume_id or None)
        return {"success": True, "method": "fc_stop", "outcome": OUTCOME_DISCARDED, "stop": result,
                "snapshot_id": snapshot_id, "snapshot_forgotten": dropped, "snapshot_note": note,
                "volume_deleted": bool(forgotten.get("volume_deleted"))}

    def _record(self, seat_id: str) -> Any:
        """The seat's registry record, or None (none, or the registry cannot be read: logged)."""
        try:
            return self._registry().get(seat_id)
        except Exception as e:
            logger.warning("fc_seat_record_unreadable", seat_id=seat_id, error=str(e))
            return None

    # --- Shelf operations (scale-from-zero and density) ---

    def tenant_snapshot_id(self, tenant_id: str) -> Optional[str]:
        """The tenant's newest hibernated worker snapshot on this host, or None (scale-from-zero restores a blank).

        The registry is the one owner of the handle: a hibernate records it
        on the seat's record, and nothing else keeps a copy. The host
        resolves the alias itself; this is what decides restore-or-mint and
        what the surfaces report.
        """
        return self._hibernated_snapshot(tenant_id, role=WORKER.name)

    def _hibernated_snapshot(self, tenant_id: str, *, role: str) -> Optional[str]:
        try:
            records = [
                r for r in self._registry().list(tenant_id=tenant_id, role=role, state=STATE_HIBERNATED)
                if r.snapshot_id and (not r.snapshot_host or r.snapshot_host == self.registry_host_id)
            ]
        except Exception as e:
            logger.warning("seat_registry_shelf_read_failed", tenant_id=tenant_id, role=role, error=str(e))
            return None
        if not records:
            return None
        return max(records, key=lambda r: r.updated_at).snapshot_id

    def _agent_answer(self, path: str, body: Dict[str, Any], *, timeout: float = 30.0, event: str, **facts: Any) -> Dict[str, Any]:
        """The host's answer to one POST; ``success: False`` with why when it gave none (logged as ``event`` with ``facts``)."""
        try:
            resp = self._agent("POST", path, timeout=timeout, json=body)
            resp.raise_for_status()
            answer = resp.json() or {}
            return answer if isinstance(answer, dict) else {"success": False, "error": "unreadable answer"}
        except Exception as exc:
            error, note = _describe(exc), _failure_note(exc)
            logger.warning(event, **facts, error=error)
            return {"success": False, "error": error, **({"note": note} if note else {})}

    def build_bundle_disk(self, oci_image_ref: str, *, size_class: str = "", packages_only: bool = False) -> Dict[str, Any]:
        """Ask the host to export a pinned bundle image into its disk and push it, then sign its manifest (a publish's last step).

        The whole image for a workspace seat's calls; ``packages_only`` for a
        bundle worker image's /opt/bundle, which its bundle seats bind.
        """
        ref = (oci_image_ref or "").strip()
        if not ref:
            return {"success": False, "error": "no image ref"}
        body = self._agent_answer(
            "/bundles/build", {"image_ref": ref, "size_class": size_class, "push": True, "packages_only": packages_only},
            timeout=1800.0, event="lifecycle_firecracker_bundle_build_failed", image_ref=ref)
        pushed = body.get("pushed") or {}
        if body.get("success") and pushed.get("manifest_key"):
            # Hosts boot it from the bucket only once the platform has signed the manifest there.
            from motet.core.security.boot_signing import BootSigningError, sign_published_manifest

            try:
                body["signature"] = sign_published_manifest(str(pushed["manifest_key"]), pushed.get("manifest") or {})
            except BootSigningError as exc:
                logger.error("lifecycle_firecracker_bundle_disk_unsigned", image_ref=ref, file=body.get("file"),
                             error=str(exc))
                return {"success": False, "error": f"bundle disk pushed but not signed: {exc}", "file": body.get("file")}
        return body

    def forget_snapshot(self, snapshot_id: str, volume_id: str = "", *, fresh_volume: bool = False) -> Dict[str, Any]:
        """Retire a snapshot on the host: it leaves the shelf and, when named, its volume goes with it.

        ``fresh_volume`` says the volume is a fresh workspace's, which was
        never pushed, so the host leaves the bucket alone.
        """
        if not snapshot_id and not volume_id:
            return {"success": False, "error": "no snapshot_id or volume_id"}
        return self._agent_answer(
            "/shelf/forget", {"snapshot_id": snapshot_id, "volume_id": volume_id, "fresh_volume": fresh_volume},
            event="lifecycle_firecracker_forget_failed", snapshot_id=snapshot_id)

    def drop_left_volumes(self, volumes: Dict[str, int]) -> Dict[str, Any]:
        """Have the host drop its copies of volumes that live on another host now; each with the generation confirmed in the bucket."""
        return self._agent_answer("/shelf/left", {"volumes": volumes}, event="lifecycle_firecracker_left_volumes_failed",
                                  volumes=sorted(volumes))

    def hand_off_tenant_valkey(self, tenant_id: str, *, asleep: bool, password: str = "") -> Dict[str, Any]:
        """Tell this host's gateway a released tenant Valkey sleeps here (``asleep``: it holds logins and asks for the wake) or left.

        The answer's ``gateway`` is where the platform's processes reach this host's gateway.
        """
        return self._agent_answer("/tenant-valkey/handoff", {"tenant_id": tenant_id, "asleep": asleep, "password": password},
                                  event="lifecycle_firecracker_valkey_handoff_failed", tenant_id=tenant_id, asleep=asleep)

    def backends(self) -> Dict[str, Any]:
        unsupported(self, Capability.MULTI_HOST, "backends")

    def move_tenant(self, tenant_id: str, host_id: str = "", *, wait_seconds: float = 120.0) -> Dict[str, Any]:
        unsupported(self, Capability.MULTI_HOST, "move_tenant")

    def _record_hibernate(self, seat_id: str, result: Dict[str, Any]) -> str:
        """Record a hibernate's outcome and return it; one that ended without a snapshot takes the running seats its seat owned.

        ``stopped`` when the host kept a workspace without a memory file
        (``outcome: stopped``, or ``workspace_terminated`` from a host that
        does not answer ``outcome``), ``hibernated`` with a snapshot. The
        host terminates a seat whose guest never quiesced, and a seat already
        gone answers ``not_running`` (a released record keeps its state; a
        running workspace's or tenant Valkey's record becomes ``stopped``,
        its volume still its host's): either way the owner is gone, so the
        seats it owned are stopped here, as a stop stops them. After a hibernate that wrote a snapshot
        nothing is stopped.
        """
        if result.get("success") and (result.get("outcome") == OUTCOME_STOPPED or result.get("note") == "workspace_terminated"):
            return self._settle_release(seat_id, result, OUTCOME_STOPPED)[0]
        if result.get("success") and result.get("snapshot_id"):
            return self._settle_release(seat_id, result, OUTCOME_HIBERNATED)[0]
        if result.get("success") and result.get("note") == "not_running" and keeps_volume(self._record(seat_id)):
            # Its VM is gone and its volume is not: the record stays, stopped, with its host and its shelf key,
            # so the next start finds the volume. A discard here would leave the volume with no record to open it.
            logger.error("fc_seat_gone_volume_record_kept", seat_id=seat_id, volume_id=volume_for(self._record(seat_id)))
            return self._settle_release(seat_id, result, OUTCOME_STOPPED)[0]
        outcome, owned = self._settle_release(seat_id, result, OUTCOME_DISCARDED)
        if outcome != OUTCOME_DISCARDED:
            return outcome  # not running and already released: its record keeps what it was put away with
        for seat in owned:
            logger.warning("fc_seat_cascade_stop", owner=seat_id, seat_id=seat,
                           reason=str(result.get("note") or result.get("error") or "no snapshot"))
            self.stop_seat(seat)
        return OUTCOME_DISCARDED

    # --- Seat registry (vault note §6a): every start, stop and hibernate is recorded ---

    def _lease_into(self, payload: Dict[str, Any], seat_id: str, *, role: str, tenant_id: str,
                    fields: Optional[Dict[str, str]] = None) -> bool:
        """Reserve the seat's record and put its lease in the start request.

        The lease must exist before the seat does (the guest reads its tenant
        KEK with it while waking). Fails closed: the host refuses a
        worker start without one, so a registry error here is the
        start's error. A blank woken for nobody gets none and is refused by
        the host: every seat is woken for a tenant.

        A seat this host already runs under a live lease is not reserved
        again: a reserve drops that lease, and the running guest (the host
        answers ``already_running`` and keeps it as it is) would lose its
        vault. Returns True when the reservation was skipped for that reason.
        """
        if not tenant_id:
            return False
        registry = self._registry()
        existing = registry.get(seat_id)
        if (
            existing is not None
            and existing.state == STATE_RUNNING
            and existing.host_id == self.registry_host_id
            and existing.lease_hash
            and existing.lease_hard_expires_at > time.time()
        ):
            return True
        token = registry.reserve(seat_id, role=role, tenant_id=tenant_id, host_id=self._registry_host(registry).host_id,
                                 fields=fields)
        if token:
            payload["vault_lease"] = token
        return False

    def _leased_start(self, payload: Dict[str, Any], seat_id: str, *, role: str, tenant_id: str,
                      fields: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """A start with its lease; a running seat's ensure keeps the lease it has.

        When the reservation was skipped (the registry says this host runs
        the seat) and the host does not in fact run it, it refuses the start
        without a lease: the record was stale, so it is retired and the start
        is made once more with a fresh reservation. A ``bundle_changed``
        refusal is not that: the host does run the seat, on another disk,
        and the caller re-mints it.
        """
        skipped = self._lease_into(payload, seat_id, role=role, tenant_id=tenant_id, fields=fields)
        _grant_settings_into(payload, tenant_id)
        if role in TASKIQ_SEAT_ROLES:
            _seat_config_into(payload)
        result = self._request(payload)
        if skipped and not result.get("success") and result.get("note") not in ("host_unreachable", "timed_out", BUNDLE_CHANGED_NOTE):
            logger.info("seat_lease_stale_running_record", seat_id=seat_id, error=result.get("error"))
            self._registry().record_discard(seat_id)
            self._lease_into(payload, seat_id, role=role, tenant_id=tenant_id, fields=fields)
            result = self._request(payload)
        return result

    # --- Shelf handle bookkeeping (contract: stop/restart is not a guess) ---

    def forget_tenant_snapshot(self, tenant_id: str) -> None:
        """The tenant's hibernated worker records name snapshots this host does not have: retire them.

        The next ensure mints a blank and claims it; the next hibernate
        records a new snapshot.
        """
        try:
            registry = self._registry()
            for record in registry.list(tenant_id=tenant_id, role=WORKER.name, state=STATE_HIBERNATED):
                registry.record_discard(record.seat_id)
                logger.info("seat_hibernated_record_forgotten", tenant_id=tenant_id, seat_id=record.seat_id)
        except Exception as e:
            logger.error("seat_hibernated_record_forget_failed", tenant_id=tenant_id, error=str(e))

    # --- Host truth ---

    def running_seat_ids(self) -> Optional[set]:
        """Seat ids the host agent is running right now, or None when unknown.

        The roster can outlive a seat: an agent restart kills every
        Firecracker process on the host and the guests never get to retire
        their readiness rows. The host's ``/shelf`` is the authority on what
        is actually running; ``None`` (agent unreachable, unexpected body)
        means "cannot tell", never "nothing is running".
        """
        shelf = self.shelf_status()
        if shelf is None:
            return None
        seats = shelf.get("seats")
        if not isinstance(seats, list):
            return None
        return {str(s.get("seat_id")) for s in seats if s.get("running") and s.get("seat_id")}

    def push_snapshot(self, snapshot_id: str = "", *, volume_id: str = "", wait_seconds: float = 0.0,
                      record: Any = None) -> Dict[str, Any]:
        """Ask the host to push a version (and a volume) to the bucket now: ``POST /shelf/push``.

        With ``wait_seconds`` the call returns once the pushes it asked for
        have run, whatever else the host has queued (or the time is up,
        ``note=still_pushing``); the answer says
        whether the version (``pushed``) and volume (``volume_pushed``) are
        in the bucket. ``record`` is the released seat's record: the push is
        sealed under its shelf key, and a record without one pushes nothing
        (``note=no_key``). What the answer says of the volume goes onto its
        ``VolumeCopy``: a push that landed, or a host that holds no file of
        it or an older copy than the bucket's, leaves the bucket's the newest.
        """
        body: Dict[str, Any] = {"snapshot_id": snapshot_id, "volume_id": volume_id, "wait_seconds": float(wait_seconds)}
        if record is not None:
            from motet.core.distributed.seats.shelf_keys import key_for_record

            grant = key_for_record(record)
            if grant is not None:
                body["shelf_key"] = grant.wire()
            body["seat_id"] = record.seat_id  # the host owes the push under it until it lands
            # The volume the push carries: the one named, else the one the record's version pairs with.
            seal_volume = volume_id or volume_for(record)
            if seal_volume:
                body["alias"] = f"{record.role}-{seal_volume}"  # the host's alias for the volume's workspace or Valkey
                confirmed, pending = volume_seal_state(self._registry(), seal_volume, record)
                body.update(volume_seal_gen=confirmed, volume_seal_pending=pending)  # the push goes up above both
        data = self._agent_answer("/shelf/push", body, timeout=float(wait_seconds) + 30.0,
                                  event="lifecycle_firecracker_push_failed", snapshot_id=snapshot_id, volume_id=volume_id)
        answered = data.get("volume_push")
        planned: Dict[str, Any] = answered if isinstance(answered, dict) else {}
        gen = int(planned.get("gen") or 0)
        try:
            if record is not None and planned.get("state") in PUSH_PLANNED and gen > 0:
                # Pending until a host confirms the upload; the copy before it stays readable meanwhile.
                ident = str(planned.get("volume_id") or volume_id)
                note_volume_push(self._registry(), ident, str(planned["state"]), gen, seat_id=record.seat_id,
                                 host_id=self.registry_host_id)
                landed = int(data.get("volume_sealed_gen") or 0)
                if ident == volume_id and landed:
                    confirm_volume_seal(self._registry(), ident, landed, seat_id=record.seat_id)
            elif volume_id and data.get("volume_note"):
                drop_volume_claim(self._registry(), volume_id, self.registry_host_id)  # no file of it here, or an older one
        except Exception as exc:
            logger.error("shelf_push_unrecorded", snapshot_id=snapshot_id, volume_id=volume_id, error=_describe(exc))
            return {"success": False, "error": f"the host took the push and it could not be recorded: {_describe(exc)}"}
        return data

    def pull_ahead(self, snapshot_id: str, *, volume_id: str, record: Any, wait_seconds: float) -> Dict[str, Any]:
        """Have the host fetch a volume that is about to move to it, and the version saved on it: ``POST /shelf/pull``.

        Refused without a generation of the volume confirmed in the bucket,
        or when this host's own copy is the newest: there is nothing to
        fetch. No claim on the volume is made (its start makes it), so an
        answer that never comes changes nothing.
        """
        from motet.core.distributed.seats.shelf_keys import key_for_record

        copy = volume_copy(self._registry(), volume_id, record)
        if not copy.gen or copy.host == self.registry_host_id:
            return {"success": False, "note": "nothing_to_pull", "error": f"no copy of volume {volume_id} in the bucket is the newest"}
        grant = key_for_record(record)
        if grant is None:
            return {"success": False, "note": "no_key", "error": f"{record.seat_id} has no shelf key"}
        body = {"snapshot_id": snapshot_id, "volume_id": volume_id, "alias": f"{record.role}-{volume_id}",
                "shelf_key": grant.wire(), "volume_seal_gen": copy.gen, "volume_seal_pending": copy.pending}
        return self._agent_answer("/shelf/pull", body, timeout=float(wait_seconds),
                                  event="lifecycle_firecracker_pull_ahead_failed", snapshot_id=snapshot_id, volume_id=volume_id)

    def seat_log_tail(self, seat_ids: List[str], *, after: float = 0.0, limit: int = 500) -> List[Dict[str, Any]]:
        """The newest tenant log lines of ``seat_ids`` on this host written after ``after`` (oldest first).

        The host keeps them in memory as its collector reads them (every
        2 s), well before they reach the bucket. Raises when the host
        cannot answer.
        """
        from urllib.parse import urlencode

        query = urlencode({"seat_ids": ",".join(seat_ids), "after": repr(float(after)), "limit": int(limit)})
        resp = self._agent("GET", f"/seats/logs?{query}", timeout=5.0)
        resp.raise_for_status()
        body = resp.json() or {}
        lines = body.get("lines") if isinstance(body, dict) else None
        return [line for line in (lines or []) if isinstance(line, dict)]

    # A link question is a read of the host's seat table: it must not wait like a start.
    RUNNING_LINK_TIMEOUT_SECONDS = 5.0

    def running_link(self, seat_id: str) -> Optional[Dict[str, Any]]:
        """The host's ``GET /seats/{seat_id}/link``: a running workspace seat's link, else None; never a start."""
        from urllib.parse import quote

        try:
            resp = self._agent("GET", f"/seats/{quote(seat_id, safe='')}/link", timeout=self.RUNNING_LINK_TIMEOUT_SECONDS)
            resp.raise_for_status()
            body = resp.json() or {}
        except Exception as exc:
            logger.warning("fc_running_link_unavailable", seat_id=seat_id, host_id=self.registry_host_id,
                           error=str(exc) or type(exc).__name__)
            return None
        link = body.get("link") if isinstance(body, dict) and body.get("running") else None
        if not isinstance(link, dict) or not link.get("host") or not link.get("secret"):
            logger.info("fc_running_link_none", seat_id=seat_id, host_id=self.registry_host_id,
                        note=(body.get("note") if isinstance(body, dict) else None))
            return None
        return link

    def shelf_status(self) -> Optional[Dict[str, Any]]:
        """The host's ``GET /shelf`` body, or None when the host cannot answer."""
        try:
            resp = self._agent("GET", "/shelf", timeout=15.0)
            resp.raise_for_status()
            body = resp.json() or {}
            return body if isinstance(body, dict) else None
        except Exception as exc:
            logger.warning("lifecycle_firecracker_shelf_unavailable", error=str(exc))
            return None

    @staticmethod
    def shelf_observation(shelf: Dict[str, Any]) -> Dict[str, Any]:
        """The part of a ``/shelf`` body the surfaces read (ADR-0154 §10), small enough to cache per host."""
        from motet.core.distributed.seats.snapshot_record import warm_snapshots

        seats: List[Dict[str, Any]] = shelf["seats"] if isinstance(shelf.get("seats"), list) else []
        snapshots: List[Dict[str, Any]] = shelf["snapshots"] if isinstance(shelf.get("snapshots"), list) else []
        volumes: List[Dict[str, Any]] = shelf["volumes"] if isinstance(shelf.get("volumes"), list) else []
        return {
            "running_seat_ids": sorted({str(s.get("seat_id")) for s in seats if s.get("running") and s.get("seat_id")}),
            # Running seats on a build older than the host's (up across a re-bake):
            # the roll replaces them (``motet.core.distributed.seats.roll``).
            "stale_seat_ids": sorted({str(s.get("seat_id")) for s in seats
                                      if s.get("running") and s.get("bake_stale") and s.get("seat_id")}),
            # Host goldens a re-bake has not recut yet; None when the host does
            # not say. The roll waits for an empty list on the seat's host.
            "stale_goldens": shelf.get("stale_goldens"),
            "seats": [
                {k: s.get(k) for k in ("seat_id", "shelf", "snapshot_id", "slot", "tenant_id", "size_class", "cpu_weight") if k in s}
                for s in seats if s.get("running")
            ],
            "snapshot_count": len(snapshots),
            "stale_snapshot_count": sum(1 for s in snapshots if s.get("bake_stale")),
            # Placement follows a snapshot to its host only when the host can still restore it.
            "stale_snapshot_ids": sorted({str(s.get("snapshot_id")) for s in snapshots if s.get("bake_stale") and s.get("snapshot_id")}),
            # In the bucket: a hibernated record naming one may wake on another host, which pulls it.
            "pushed_snapshot_ids": sorted({str(s.get("snapshot_id")) for s in snapshots if s.get("pushed") and s.get("snapshot_id")}),
            # The pusher's counts and what the host still owes the bucket (``owed``: counts only, not the list).
            "shelf_sync": _shelf_sync_summary(shelf.get("shelf_sync")),
            # Whether linked seats here are reachable from other hosts.
            "links": shelf.get("links"),
            # The tenants whose Valkey the host's gateway knows: the fleet hands off again a sleeping one that is missing.
            "valkey_handoffs": shelf.get("valkey_handoffs"),
            # The goldens on the host by kind and size class (Infrastructure › Snapshots groups them):
            # a snapshot of no tenant.
            "goldens": sorted(
                ({"snapshot_id": str(s.get("snapshot_id")), "kind": str(s.get("kind") or ""),
                  "size_class": str(s.get("size_class") or ""), "stale": bool(s.get("bake_stale"))}
                 for s in snapshots if s.get("snapshot_id") and not s.get("tenant_id")),
                key=lambda g: (g["kind"], g["size_class"], g["snapshot_id"])),
            # What a hibernated record can still come back from: reconcile
            # retires records naming a snapshot the shelf no longer has.
            "snapshot_ids": sorted({str(s.get("snapshot_id")) for s in snapshots if s.get("snapshot_id")}),
            "cpu_shares": shelf.get("cpu_shares"),
            "admission": shelf.get("admission"),
            "stamp": shelf.get("stamp"),
            # What the host is made of, runs its seats on, and offers; the reconcile keeps them on the host's row.
            "hardware": shelf.get("hardware"),
            "substrate": shelf.get("substrate"),
            "offers": shelf.get("offers"),
            # The warm snapshots, for the reconcile's inventory sync (not cached).
            "warm_snapshots": warm_snapshots(shelf),
            # The volumes here that are the bucket's sealed copy, at that generation (not written since).
            "sealed_volumes": {str(v["volume_id"]): int(v.get("sealed_gen") or 0) for v in volumes
                               if v.get("volume_id") and int(v.get("sealed_gen") or 0) > 0},
            # What the workspace volumes held here take on the host's disk (allocated blocks of each sparse file).
            "volume_bytes": {str(v["volume_id"]): int(v.get("allocated_bytes") or 0) for v in volumes if v.get("volume_id")},
        }

    def observe_host(self) -> Optional[Dict[str, Any]]:
        """This host's ``/shelf``, summarised for the registry (ADR-0154 §10); None when it cannot answer.

        A volume this host holds as the bucket's sealed copy confirms that
        generation (``confirm_volume_seal``).
        """
        shelf = self.shelf_status()
        if shelf is None:
            return None
        observation = self.shelf_observation(shelf)
        self._confirm_volume_seals(observation.get("sealed_volumes") or {})
        self._send_owed_keys(shelf)
        return observation

    def _send_owed_keys(self, shelf: Dict[str, Any]) -> None:
        """Answer the pushes the host owes and cannot make without a seat's key; never raises.

        An agent restart drops the keys of the pushes it had queued, and a
        failed push gives its key up too. Each due one (``shelf_sync.owed``)
        gets its seat record's key through ``push_snapshot``. One no record
        can key is dropped on the host. A stored key that does not open now
        is sent as none; the host waits longer before asking again.
        """
        sync = shelf.get("shelf_sync")
        owed = sync.get("owed") if isinstance(sync, dict) else None
        entries = [e for e in ((owed or {}).get("entries") or []) if isinstance(e, dict) and e.get("due")]
        if not entries:
            return
        registry = self._registry()
        for entry in entries[:OWED_PER_OBSERVATION]:
            kind, ident, seat_id = str(entry.get("kind") or ""), str(entry.get("ident") or ""), str(entry.get("seat_id") or "")
            try:
                record = registry.get(seat_id) if seat_id else None
                reason = self._owed_unkeyable(record, kind, ident)
                if reason:
                    self._drop_owed(kind, ident, reason, submitted_at=float(entry.get("submitted_at") or 0.0))
                    continue
                answer = (self.push_snapshot(ident, record=record) if kind == "version"
                          else self.push_snapshot("", volume_id=ident, record=record))
                if not answer.get("success") or answer.get("note") == "no_key" or not _owed_sent(answer, kind, ident):
                    logger.warning("shelf_owed_key_not_sent", host_id=self.registry_host_id, job=f"{kind}:{ident}",
                                   seat_id=seat_id, note=answer.get("note"), error=answer.get("error"))
                else:
                    logger.info("shelf_owed_key_sent", host_id=self.registry_host_id, job=f"{kind}:{ident}",
                                seat_id=seat_id, queued=answer.get("queued_now"))
            except Exception as exc:
                logger.error("shelf_owed_key_failed", host_id=self.registry_host_id, job=f"{kind}:{ident}",
                             seat_id=seat_id, error=str(exc), error_type=type(exc).__name__)

    def _owed_unkeyable(self, record: Any, kind: str, ident: str) -> str:
        """Why no record can key an owed push on this host, or ''."""
        if record is None:
            return "no record"
        if not is_released(record.state):
            # Its seat runs again (here or elsewhere): that seat's release queues its own push.
            return f"the seat is {record.state}"
        if record.home_host != self.registry_host_id:
            return f"the seat lives on {record.home_host}"
        if kind == "version" and record.snapshot_id != ident:
            return f"the record names version {record.snapshot_id or '(none)'}"
        if kind == "volume" and volume_for(record) != ident:
            return f"the record names volume {volume_for(record) or '(none)'}"
        if kind not in ("version", "volume"):
            return f"not a push kind: {kind}"
        if not (getattr(record, "fields", None) or {}).get(SHELF_KEY_FIELD):
            return "the record holds no shelf key"
        return ""

    def _drop_owed(self, kind: str, ident: str, reason: str, *, submitted_at: float) -> None:
        """Drop one owed push on the host; it refuses when the push was queued again since (``submitted_at``)."""
        resp = self._agent("POST", "/shelf/owed/drop", timeout=15.0,
                           json={"kind": kind, "ident": ident, "reason": reason, "submitted_at": submitted_at})
        resp.raise_for_status()
        body = resp.json() if resp.content else {}
        if isinstance(body, dict) and body.get("success"):
            logger.warning("shelf_owed_dropped", host_id=self.registry_host_id, job=f"{kind}:{ident}", reason=reason)
        else:
            logger.info("shelf_owed_not_dropped", host_id=self.registry_host_id, job=f"{kind}:{ident}",
                        note=(body or {}).get("note") if isinstance(body, dict) else None)

    def _confirm_volume_seals(self, sealed: Dict[str, int]) -> None:
        """Confirm each volume's sealed generation a host reports; one this process confirmed already is skipped."""
        for volume_id, gen in sealed.items():
            if not gen or _CONFIRMED.get(volume_id) == gen:
                continue
            try:
                confirm_volume_seal(self._registry(), volume_id, int(gen))
                _CONFIRMED[volume_id] = int(gen)
                if len(_CONFIRMED) > 10_000:
                    _CONFIRMED.clear()
            except Exception as exc:
                logger.error("volume_seal_confirm_failed", volume_id=volume_id, gen=gen, error=str(exc),
                             error_type=type(exc).__name__)

    # --- Wire ---

    def _shelf_key_into(self, payload: Dict[str, Any]) -> None:
        """A start of a tenant's seat carries its shelf key; one that cannot be had now goes without (logged)."""
        if payload.get("action") != "start" or payload.get("shelf_key"):
            return
        try:
            registry = self._registry()
        except Exception as exc:
            logger.error("shelf_key_unavailable", seat_id=payload.get("seat_id"), stage="registry", error=str(exc))
            return
        grant = resolve_for_start(registry, payload)
        if grant is not None:
            payload["shelf_key"] = grant.wire()

    def _claim_volume_into(self, payload: Dict[str, Any], first: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], Optional[_Claim]]:
        """Decide which copy of its volume a start opens, and claim the volume for this host: ``(refusal, claim)``.

        The payload names the generations the bucket's copy may be at and
        whether the newest copy is this host's own (``volume_local``). A
        newest copy on another host refuses the start (``volume_elsewhere``,
        ``volume_host``) until that host has pushed it, unless that host is
        lost: then the bucket's is the newest there is (logged at error). A
        blank start (``fresh_volume``) opens no copy, so none holds it back.

        ``first``: what a seat's record says when it has none yet. It is
        written here, before the start is sent (``record_first``).
        """
        volume_id = str(payload.get("volume_id") or "")
        if payload.get("action") != "start" or payload.get("shelf") not in VOLUME_ROLES or not volume_id:
            return None, None
        blank = bool(payload.get("fresh_volume"))
        try:
            registry = self._registry()
            record = registry.get(str(payload.get("seat_id") or ""))
            copy = volume_copy(registry, volume_id, record)
            holder = registry.get_host(copy.host) if copy.host and copy.host != self.registry_host_id else None
            lost = copy.host not in ("", self.registry_host_id) and (holder is None or holder.state == HOST_STATE_LOST)
            if not blank and holder is not None and not lost:
                return {"success": False, "method": "firecracker", "note": VOLUME_ELSEWHERE, "volume_host": copy.host,
                        "error": f"the newest copy of volume {volume_id} is on host {copy.host} and not in the bucket yet"}, None
            if not blank and lost:
                logger.error("volume_newest_copy_lost", volume_id=volume_id, seat_id=payload.get("seat_id"),
                             lost_host=copy.host, host_id=self.registry_host_id, gen=copy.gen, pending=copy.pending,
                             reason="its host is lost: the start opens the bucket's copy, without what was written since")
            payload["volume_local"] = copy.newest_on(self.registry_host_id)
            if blank and copy == VolumeCopy():
                return None, None  # made for one call: no copy of it is ever looked for
            recorded = False
            if record is None and first is not None:
                wire = payload.get("shelf_key")
                key = {SHELF_KEY_FIELD: stored_from_wire(wire)} if wire else {}
                recorded = registry.record_first(
                    str(payload["seat_id"]), tenant_id=str(payload.get("tenant_id") or ""), host_id=self.registry_host_id,
                    **{**first, "fields": {**first["fields"], **key}})
            stray = record is not None and is_released(record.state) and newest_copy_host(registry, record) != self.registry_host_id
            claim = _Claim(registry, volume_id, *claim_volume(registry, volume_id, self.registry_host_id, record, holder_lost=lost),
                           recorded, stray)
            if claim.claimed.gen:
                payload["volume_seal_gen"] = claim.claimed.gen
            if claim.claimed.pending:
                payload["volume_seal_pending"] = claim.claimed.pending
            return None, claim
        except Exception as exc:
            # Without it the host could open an older copy than the newest: fail the start instead.
            logger.error("volume_seal_unavailable", seat_id=payload.get("seat_id"), volume_id=volume_id, error=str(exc),
                         error_type=type(exc).__name__)
            return {"success": False, "method": "firecracker", "note": "volume_seal_unavailable",
                    "error": f"the volume's recorded copy could not be read: {exc}"}, None

    def _request(self, payload: Dict[str, Any], first: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """One lifecycle call to the host; a volume seat's start with its volume settled first (``_claim_volume_into``)."""
        self._shelf_key_into(payload)
        elsewhere, claim = self._claim_volume_into(payload, first)
        if elsewhere is not None:
            return elsewhere
        result = self._send(payload)
        if claim is not None and (result.get("note") in NOTHING_RAN_NOTES
                                  or (claim.stray and result.get("note") == "already_running")):
            claim.undo(str(payload["seat_id"]))
        return result

    def _send(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        worker_id = payload.get("seat_id")
        action = payload.get("action")
        # The record's copy of the key, taken before the payload leaves (a caller may reuse or change it).
        stored = stored_from_wire(payload["shelf_key"]) if action == "start" and payload.get("shelf_key") else ""
        began = time.monotonic()
        try:
            # A start may take minutes; a connect must not: a host that is
            # gone fails at the connect and the fleet passes the start on.
            resp = self._agent("POST", LIFECYCLE_PATH, timeout=float(self.timeout_seconds), json=payload)
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
            success = data.get("success", False)
            result = {
                "success": success,
                "method": "firecracker",
                **{
                    k: v
                    for k, v in data.items()
                    # ``link``: a side seat's link (a workspace's endpoint and secret; an MCP server seat's secret).
                    # ``guest_mem_mib`` and ``oom_kills``: what a hibernated run used (``usage.run_usage``).
                    if k in ("error", "note", "outcome", "snapshot_id", "slot", "shelf", "timings", "link", "volume_id",
                             "bundle", "size_class", "mem_mib", "warm", "service", "guest_mem_mib", "oom_kills",
                             "volume_push")
                    and v is not None
                },
            }
            if action == "start" and success:
                result["wake_seconds"] = round(time.monotonic() - began, 3)
            if stored:
                result[SHELF_KEY_RESULT] = stored
            if result.get("shelf") is None and payload.get("shelf"):
                result["shelf"] = payload["shelf"]
            if not success and "error" not in result:
                result["error"] = resp.text or f"HTTP {resp.status_code}"
            return result
        except httpx.HTTPStatusError as e:
            logger.warning(
                "lifecycle_firecracker_backend_error",
                worker_id=worker_id,
                action=action,
                status_code=e.response.status_code,
            )
            return {
                "success": False,
                "method": "firecracker",
                "error": f"HTTP {e.response.status_code}: {e.response.text[:200]}",
            }
        except Exception as e:
            note = _failure_note(e)
            error = _describe(e)
            logger.warning(
                "lifecycle_firecracker_backend_exception",
                worker_id=worker_id,
                action=action,
                error=error,
                error_type=type(e).__name__,
                note=note,
                seconds=round(time.monotonic() - began, 3),
                exc_info=True,
            )
            return {"success": False, "method": "firecracker", "error": error, **({"note": note} if note else {})}
