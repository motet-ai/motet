"""
Motet - Seat registry hooks: what every lifecycle backend records

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22


Description:
    The seat registry is the control plane's record of every seat,
    whatever runs it. A lifecycle backend mixes this in and calls two
    hooks around its own operations: ``_registry_start`` after a start or
    wake, ``_settle_release`` after a hibernate, stop or discard, with the
    outcome the backend answers (``hibernated``, ``stopped``, ``discarded``);
    it returns the outcome that holds, so a seat already released keeps
    its state in one place for every backend. The hooks
    never fail the seat operation: a registry outage costs a record, not a
    seat.

    A backend also says what it can *observe* on its host by overriding
    ``observe_host`` (a Firecracker host's ``/shelf``; ``docker ps`` on a
    Docker host). ``observe_seat_hosts`` records that observation every few
    seconds, which routing reads to skip seats the host no longer runs,
    and when a seat it ran before is gone publishes the roster groups and
    fails what the seat was delivered and never finished (worker lost);
    ``reconcile_seat_registry`` records it too and turns it into the drift
    report and the fixes the scheduled reconcile makes, and fails whatever
    is still on the stream of a seat it retires. Each backend names its host
    (``registry_host_id``); the registry is keyed by it, so substrates can
    sit side by side.

Dependencies:
    - motet.core.distributed.seats.registry: ``SeatRegistry``, ``SeatHost``
      and the record states the hooks write
    - motet.core.distributed.seats.tenant: ``_is_ghost_seat`` (imported at
      call time) for roster rows of seats the host does not run
    - motet.core.distributed.worker_readiness: the roster the ghost sweep prunes
    - structlog: every hook failure is a warning, never an exception

Usage:
    class MyBackend(SeatRegistryHooks):
        registry_host_id = "my-host"
        registry_agent_url = "https://my-host:9400"

        def observe_host(self): ...
        def start_x(self, ...):
            result = ...
            self._registry_start(seat_id, result, role="worker", tenant_id=tenant)
            return result

Notes:
    - A failed start releases a ``starting`` reservation and its lease;
      ``already_running`` touches a record that runs or starts instead of
      restarting its generation. A released record whose seat this host kept
      running is recorded as a start (a start whose answer the platform
      never recorded), so its idle release follows, when the seat's volume
      has its newest copy here (a seat with no volume: when it was released
      here); any other is touched and logged at error. The recorded
      ``link`` never carries the seat's ``secret``.
    - A start records what the host says it restored (size class, committed
      MiB, warm or cold, the wake's seconds), which the seat's usage entry
      carries; a release records what the run used (``usage.run_usage`` of
      the host's answer: peak, out-of-memory kills) on its stop entry.
    - ``hibernated`` is honoured only with a snapshot id; a ``stopped``
      record names no snapshot (a stopped Docker seat names its container in
      ``fields["container"]``). A hibernate the host ended by terminating the
      seat (``quiesce_timeout_terminated``) is recorded as a discard.
      A workspace or tenant Valkey ended that way keeps its volume: the host
      answers ``quiesce_timeout_stopped`` with ``outcome: stopped``, and the
      record stays ``stopped``.
    - ``reconcile_seat_registry(act=True)`` retires records the host does
      not run, removes ghost roster rows and terminates the seats a
      retired record owned, each past ``RECONCILE_GRACE_SECONDS``; None from
      ``observe_host`` means "cannot tell" and skips all of it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import time

import structlog

from motet.core.distributed.seats.backends import OUTCOME_DISCARDED
from motet.core.distributed.seats.registry import (
    DEFAULT_HOST_ID,
    STATE_HIBERNATED,
    STATE_STARTING,
    STATE_STOPPED,
    SeatHost,
    SeatRegistry,
    is_released,
    get_seat_registry,
)
from motet.core.distributed.seats.shelf_keys import newest_copy_host
from motet.core.distributed.seats.usage import WAKE_COLD, WAKE_WARM, run_usage

# A hibernate the host could not finish: the guest never quiesced and the host terminated it.
QUIESCE_TIMEOUT_TERMINATED = "quiesce_timeout_terminated"
# A workspace or tenant Valkey whose guest never quiesced: the host ended the seat and kept its volume (``stopped``).
QUIESCE_TIMEOUT_STOPPED = "quiesce_timeout_stopped"

logger = structlog.get_logger(__name__)


class SeatRegistryHooks:
    """Mixin: record seat starts, stops and shelvings; cache this host's observation."""

    registry_host_id: str = DEFAULT_HOST_ID
    registry_agent_url: str = ""

    # --- host ---

    def _registry(self) -> SeatRegistry:
        return get_seat_registry()

    def _registry_host(self, registry: Optional[SeatRegistry] = None) -> SeatHost:
        """This backend's host record, written on first use and when its agent url changes."""
        registry = registry or self._registry()
        existing = registry.get_host(self.registry_host_id)
        if existing is not None and existing.agent_url == self.registry_agent_url:
            return existing
        return registry.upsert_host(SeatHost(host_id=self.registry_host_id, agent_url=self.registry_agent_url))

    # --- hooks ---

    def _registry_start(
        self,
        seat_id: str,
        result: Dict[str, Any],
        *,
        role: str,
        tenant_id: str = "",
        snapshot_id: Optional[str] = None,
        **fields: Any,
    ) -> None:
        """Record a started (or woken) seat. Never fails the seat operation.

        A failed start releases a reservation made before it (a lease
        reserved for a Firecracker wake). ``already_running`` touches the
        existing record instead of restarting its generation.
        """
        if not result.get("success"):
            if result.get("note") == "timed_out":
                # The host had the start and may still finish it: the
                # reservation stays, and the reconcile promotes it when the
                # host reports the seat running or retires it when it does not.
                logger.warning("seat_registry_start_timed_out", seat_id=seat_id, role=role, host_id=self.registry_host_id)
                return
            try:
                registry = self._registry()
                reserved = registry.get(seat_id)
                if reserved is not None and reserved.state == STATE_STARTING:
                    registry.record_discard(seat_id)  # the reservation and its lease die with the failed start
            except Exception as e:
                logger.warning("seat_registry_unreserve_failed", seat_id=seat_id, error=str(e))
            return
        try:
            registry = self._registry()
            host = self._registry_host(registry)
            if result.get("note") == "already_running":
                known = registry.get(seat_id)
                # A volume seat's is this host's when the volume's newest copy is, wherever it was last released.
                here = known is None or newest_copy_host(registry, known) == host.host_id
                if known is not None and not (is_released(known.state) and here):
                    if is_released(known.state):
                        # Released on another host, yet this host runs it: a copy no record follows. Recording
                        # it here could take the seat from the host the record names; an operator decides.
                        logger.error("seat_registry_running_unrecorded", seat_id=seat_id, role=role,
                                     host_id=host.host_id, record_host=known.host_id, record_state=known.state)
                    registry.touch(seat_id)  # the record and any lease stand; the ensure is a new generation
                    return
                # No record, or a released one of a seat this host runs (a start the platform sent and never
                # recorded: it timed out, or its process was killed before the answer): the run is recorded
                # as a start, so the idle release puts it to sleep and a volume it keeps is uploaded.
                if known is not None:
                    logger.warning("seat_registry_running_adopted", seat_id=seat_id, role=role,
                                   host_id=host.host_id, record_state=known.state)
            # What the host says it restored: the size class and memory it
            # committed, whether the version was the tenant's own (warm) or a
            # golden (cold), and how long the wake took; for metering.
            fields["size_class"] = fields.get("size_class") or str(result.get("size_class") or "")
            warm = result.get("warm")
            registry.record_start(
                seat_id,
                role=role,
                tenant_id=tenant_id or "",
                host_id=host.host_id,
                snapshot_id=str(snapshot_id if snapshot_id is not None else result.get("snapshot_id") or ""),
                # The owner's address, without the seat's link secret: the
                # registry is read by views and the API (ADR-0154 §11).
                link={k: v for k, v in (result.get("link") or {}).items() if k not in ("secret", "routable")} or None,
                slots=int(fields.pop("slots", 0) or 0),
                mem_mib=int(result.get("mem_mib") or 0),
                wake="" if warm is None else (WAKE_WARM if warm else WAKE_COLD),
                wake_seconds=result.get("wake_seconds"),
                **fields,
            )
        except Exception as e:
            logger.warning("seat_registry_start_failed", seat_id=seat_id, role=role, host_id=self.registry_host_id, error=str(e))

    def _record_outcome(
        self,
        seat_id: str,
        result: Dict[str, Any],
        outcome: str,
        *,
        snapshot_id: Optional[str] = None,
        fields: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """``_settle_release`` for a caller that needs only the running seats the seat owned."""
        return self._settle_release(seat_id, result, outcome, snapshot_id=snapshot_id, fields=fields)[1]

    def _settle_release(
        self,
        seat_id: str,
        result: Dict[str, Any],
        outcome: str,
        *,
        snapshot_id: Optional[str] = None,
        fields: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, List[str]]:
        """Record what a hibernate, stop or discard did to a seat; returns the outcome that holds and the running seats it owned.

        Never fails the seat operation. The outcome that holds is ``outcome``,
        except for a seat the host had nothing to stop (``not_running``)
        whose record is already released: it keeps its released state.

        ``outcome`` is ``hibernated`` (honoured only with a snapshot id: a
        hibernate the host answered with ``quiesce_timeout_terminated``, its
        guest never quiesced, is a discard), ``stopped`` (the record stays
        with no snapshot; ``fields`` adds what the backend keeps it by) or
        ``discarded`` (the record goes).
        """
        if not result.get("success") and result.get("note") != QUIESCE_TIMEOUT_TERMINATED:
            return outcome, []
        kept_snapshot = str(snapshot_id if snapshot_id is not None else result.get("snapshot_id") or "")
        try:
            registry = self._registry()
            previous = registry.get(seat_id)
            if previous is not None and previous.host_id and self.registry_host_id and previous.host_id != self.registry_host_id:
                # A host's stop speaks for its own seat only. Seat ids are
                # stable (an MCP instance's, a tenant Valkey's), so after a fail-over
                # the record under this id is the replacement on another host:
                # stopping the leftover here must not retire it.
                logger.info("seat_registry_stop_elsewhere", seat_id=seat_id, stopped_on=self.registry_host_id, record_host=previous.host_id)
                return outcome, []
            if result.get("note") == "not_running" and not kept_snapshot:
                # The host had nothing to stop. A record already released
                # keeps what it was put away with (a snapshot, a volume): a
                # second release of an idle tenant must not turn its warm
                # seat into a terminated one.
                if previous is not None and is_released(previous.state):
                    return previous.state, []
            usage = run_usage(result)
            if outcome == STATE_HIBERNATED and kept_snapshot:
                return outcome, registry.record_release(seat_id, STATE_HIBERNATED, snapshot_id=kept_snapshot, usage=usage)
            if outcome == STATE_STOPPED:
                return outcome, registry.record_release(seat_id, STATE_STOPPED, fields=fields, usage=usage)
            return OUTCOME_DISCARDED, registry.record_discard(seat_id, usage=usage)
        except Exception as e:
            logger.warning("seat_registry_stop_failed", seat_id=seat_id, outcome=outcome, error=str(e))
            return outcome, []

    # --- observation ---

    def observe_host(self) -> Optional[Dict[str, Any]]:
        """What this host runs right now, or None when it cannot be asked.

        The dict carries at least ``running_seat_ids``; a backend adds what
        its host reports (``seats``, ``admission``, ...).
        None is "cannot tell", never "nothing is running".
        """
        return None

    def observe_seat_hosts(self) -> Dict[str, bool]:
        """Record what this host runs now, for routing's ghost check; {host_id: answered}.

        Cheaper than the reconcile (one ``observe_host``, one write) and run
        every few seconds, so a seat that died without retiring leaves
        routing within one interval. A host that cannot answer leaves its
        last observation to age into "unknown".
        """
        registry = self._registry()
        host = self._registry_host(registry)
        observation = self.observe_host()
        if observation is None:
            return {host.host_id: False}
        previous = registry.host_observation(host.host_id) or {}
        registry.record_observation(host.host_id, observation)
        gone = set(previous.get("running_seat_ids") or []) - set(observation.get("running_seat_ids") or [])
        if gone:
            # A seat died or stopped: the seats' rosters drop it now, not at the next periodic publish.
            from motet.core.distributed.tenant_roster import publish_now

            publish_now("seat_host_observation")
            _fail_lost_commands(gone, delivered_only=True)
        return {host.host_id: True}

    def reconcile_seat_registry(self, *, act: bool = True) -> Optional[Dict[str, Any]]:
        """Cache this host's observation for the seat surfaces, report drift, and make the registry true.

        With ``act`` (ADR-0154 §4, queue item 3): registry records the host
        does not run are retired, roster rows of minted seats the host does
        not run are removed, and the seats a retired record owned (a
        workspace whose worker is gone) are terminated. Each is past the
        registry's grace, so a seat that is
        starting is not mistaken for one that is gone. None when the host
        cannot answer: "cannot tell" is never "nothing runs".
        """
        observation = self.observe_host()
        if observation is None:
            return None
        running = set(observation.get("running_seat_ids") or [])
        registry = self._registry()
        host = self._registry_host(registry)
        try:
            registry.record_observation(host.host_id, observation)
        except Exception as e:  # the report is still worth returning
            logger.warning("seat_observation_record_failed", host_id=host.host_id, error=str(e))
        report: Dict[str, Any] = {
            "host_id": host.host_id, "running_on_host": len(running), "running_seat_ids": sorted(running),
            **registry.reconcile(
                host.host_id, running, act=act, snapshot_ids=observation.get("snapshot_ids"),
                pushed_snapshot_ids=observation.get("pushed_snapshot_ids"),
            ),
        }
        if isinstance(observation.get("warm_snapshots"), list):
            # For the fleet's inventory sync; the fleet drops it from what it returns.
            report["warm_snapshots"] = observation["warm_snapshots"]
        if not act:
            return report
        report["orphans_terminated"] = []
        stop = getattr(self, "stop_seat", None)
        for seat_id in report.get("orphans") or []:
            try:
                if stop is not None:
                    stop(seat_id)
                else:
                    registry.record_discard(seat_id)
                report["orphans_terminated"].append(seat_id)
            except Exception as e:
                logger.warning("seat_orphan_terminate_failed", seat_id=seat_id, error=str(e))
        report["rows_removed"] = self._remove_ghost_rows(registry, running, host_id=host.host_id)
        _fail_lost_commands(
            set(report.get("retired") or []) | set(report["orphans_terminated"]) | set(report["rows_removed"]),
            delivered_only=False,
        )
        if report["retired"] or report["orphans_terminated"] or report["rows_removed"] or report.get("hibernated_retired"):
            logger.info(
                "seat_registry_reconciled", host_id=host.host_id, retired=report["retired"],
                orphans_terminated=report["orphans_terminated"], rows_removed=report["rows_removed"],
                hibernated_retired=report.get("hibernated_retired") or [],
            )
        return report

    def _remove_ghost_rows(self, registry: SeatRegistry, running: set, *, host_id: str = "") -> List[str]:
        """Roster rows of minted seats this host does not run, past the grace: routing must not see them.

        Only this host's seats are judged against this host's running set: a
        row whose record names another host is that host's reconcile's
        business (on a fleet, judging every row against one host retired the
        other host's seats every two minutes). A row with no record at all
        is judged against every fresh observation together. Each row is
        removed from the scope it was listed in: a seat whose record is gone
        has no tenant to find it by, so a removal by worker id alone would
        look in the unprefixed rows and leave a tenant's row in place.
        """
        from motet.core.distributed.seats.tenant import _is_ghost_seat
        from motet.core.distributed.worker_readiness import get_readiness_service

        removed: List[str] = []
        try:
            readiness = get_readiness_service()
            by_scope = readiness.all_workers_by_scope()
        except Exception as e:
            logger.warning("seat_ghost_rows_unreadable", error=str(e))
            return removed
        now = time.time()
        fleet_running: Any = None
        fleet_running_read = False
        for scope, worker_id, info in [(s, w, i) for s, rows in by_scope.items() for w, i in rows.items()]:
            record = registry.get(str(worker_id))
            if record is not None and host_id and record.host_id and record.host_id != host_id:
                continue  # another host's seat
            if record is None:
                if not fleet_running_read:
                    fleet_running, fleet_running_read = registry.observed_running_ids(), True
                if fleet_running is None:
                    continue  # nobody fresh can say
                against = fleet_running | set(running)
            else:
                against = running
            if not _is_ghost_seat(info, running=against):
                continue
            if record is not None and now - record.updated_at < registry.RECONCILE_GRACE_SECONDS:
                continue  # a seat still coming up
            try:
                readiness.remove_worker_in_scope(str(worker_id), scope)
                if str(worker_id) not in removed:
                    removed.append(str(worker_id))
            except Exception as e:
                from motet.core.distributed.tenant_valkey_sleep import skipped_tenant

                # Its tenant's Valkey sleeps or does not answer: the row goes on the reconcile that reads it again.
                if skipped_tenant(e, what="seat_ghost_rows", tenant_id=str(getattr(info, "assigned_tenant_id", "") or "")):
                    continue
                logger.warning("seat_ghost_row_remove_failed", worker_id=worker_id, error=str(e))
        return sorted(removed)



def _fail_lost_commands(seat_ids: Any, *, delivered_only: bool) -> None:
    """Fail the commands of seats the host no longer runs, so no caller waits out its timeout.

    When a seat leaves the host's running set, what it was delivered and
    never acknowledged is failed at once ("worker lost"). A seat that
    hibernated drained first and has nothing pending, so this is a no-op
    for it. Undelivered commands are left for their callers to pull back
    and route again; when the reconcile retires the seat, whatever is still
    on its stream is failed and the stream deleted.
    """
    from motet.core.distributed.command_reclaim import fail_delivered_commands, fail_worker_commands

    for seat_id in sorted(set(seat_ids or ())):
        try:
            if delivered_only:
                fail_delivered_commands(seat_id)
            else:
                fail_worker_commands(seat_id)
        except Exception as e:
            logger.warning("seat_lost_commands_fail_failed", seat_id=seat_id, error=str(e), exc_info=True)

__all__ = ["SeatRegistryHooks"]
