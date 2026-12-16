"""
Motet - Firecracker Seat Fleet

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The lifecycle backend for Firecracker hosts: one ``FirecrackerSeatBackend``
    per host row in the seat registry, behind one router that keeps the
    same contract (``SeatBackend``). A start is placed: it goes to the host
    that holds what the seat would restore from, else to the host placement
    picks, each host tried with the version to hint at. An action on an
    existing seat goes to the host its record names. The reconcile runs per host and refreshes each host row with the
    stamp and admission report its shelf answered, then syncs the snapshot
    inventory with the answering shelves and closes seat usage runs no stop
    reached (``catalog.seat_snapshots``, ``audit.seat_usage``). It also
    stops a seat a host runs that no record names, once two passes past
    the grace have seen it (``_stop_strays``), so a seat left without its
    record (the platform Valkey lost) does not serve beside its
    replacement.

    Hosts come from the registry's host table, which the environment names
    (``MOTET_LIFECYCLE_FC_BASE_URL`` with ``MOTET_FC_HOST_ID``, and
    ``MOTET_LIFECYCLE_FC_HOSTS`` as ``id=url`` pairs) and the seats API adds
    to (``POST /api/v1/seats/hosts``). A host marked ``draining`` takes no new
    seats.

Dependencies:
    - motet.core.distributed.seats.backends_firecracker: the per-host backend
    - motet.core.distributed.seats.registry: host rows, seat records, the
      reconcile and its observations

Usage:
    from motet.core.distributed.seats.backends import get_lifecycle_backend

    fleet = get_lifecycle_backend()          # MOTET_LIFECYCLE_BACKEND=firecracker
    fleet.start_seat(SeatStart(role="worker", seat_id="core_ab12cd34", tenant_id="acme"))  # placed
    fleet.hibernate_seat("core_ab12cd34", "acme")        # routed by its record
    fleet.discard_seat("bundle_0d84c43e84")              # routed by its record
    fleet.running_link("workspace_ab12cd34")             # its record's host only; None when not running
    fleet.observe_seat_hosts()                           # every host's /shelf, every few seconds
    fleet.reconcile_seat_registry(act=True)              # every host

Notes:
    - The fleet adds ``PLACE_BY_LOAD`` and ``MULTI_HOST`` to a host's
      capabilities; ``backends()`` lists the hosts and ``move_tenant``
      re-homes a released tenant.
    - Placement: a seat with a snapshot restores where it is; a new seat
      goes to the active host with the least work on its hibernate gate,
      then the fewest running seats plus tenant versions per vCPU (the
      wakes running and still to come), then the lowest committed ratio,
      then the fewest seats; a host that
      refuses for capacity passes the start to the next. A seat of a tenant
      with its own Valkey starts only on that Valkey's host and waits for
      room there (``_candidates``). The hosts behind a
      seat's own host (where its version is, where its owner runs) are
      ranked only when that host passes the start on: ranking reads every
      host's shelf, and a wake burst would otherwise ask each host for its
      shelf once per wake. A host's seats
      include the starts any platform member has sent it that its shelf
      does not list yet (``SentStarts``, in Valkey), so the seats of one
      burst spread whichever member places them.
    - A bundle seat whose pin changed is re-minted on the host its record
      names before the new start is placed (``remint_bundle_seat_on_new_pin``).
    - Placement fails closed. A registry read it needs (the seat's record,
      the tenant's hibernated records, a host's observation, a linked
      seat's owner) that fails raises ``SeatPlacementUnavailable`` before
      any start is sent, so the ensure fails at once and the next one
      retries; a failed read is never "no record" or "no snapshot". The
      seat's record is read once per placement and a linked seat's owner
      once per start (placement and the link share the answer).
    - ``registry_host_id`` is empty on the fleet: a lookup by it lists every
      host, which is the right answer for a fleet.
    - A stray (a seat a host runs that no record of that host names, that
      is not a start in flight, and that is not stopped as an orphan) is
      stopped when the role keeps no state of its own, by the host alone
      (``stop_stray``: no record or roster row is touched). A workspace or
      a tenant Valkey is never stopped this way: it is reported (``kept``)
      and left running. The first sighting of each stray is kept per host
      in ``motet:seats:strays:{host}``. At most ``STRAYS_STOPS_PER_PASS`` are
      stopped a host each pass, and none when strays are most of what a
      host runs (an operator decides). Anything that cannot be read stops
      nothing.
    - A lost host that answers again is fenced (``_fence``): every seat it
      runs that no running record names is stopped before it takes seats.
      A workspace or tenant Valkey is stopped by the host alone: with no
      record under its id (or one released on this host) its volume is
      held and pushed (``kept``), so its next wake opens it; with a record
      on another host the copy is a fork, stopped without a hold or a push
      and logged at error (``forked``).
    - A host's backend is built by its row's ``substrate`` (``HOST_BACKENDS``),
      and a start is placed only on hosts whose ``offers`` cover the role's
      ``needs``: a mixed fleet is host rows naming their substrate and what
      they offer, and a role naming what it needs.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Tuple

import structlog

from motet.core.distributed.seats.backends import Capability, SeatBackend
from motet.core.distributed.seats.backends_firecracker import FirecrackerSeatBackend
from motet.core.distributed.seats.roles import (
    BUNDLE,
    MCP_SERVER,
    SEAT_ROLES,
    VALKEY,
    WORKER,
    WORKSPACE,
    SeatStart,
    volume_for,
)
from motet.core.distributed.seats.shelf_keys import note_volume_push
from motet.core.distributed.tenant_keys import scoped_lock_key
from motet.core.workers.concurrency_primitives import worker_sleep
from motet.core.distributed.seats.registry import (
    HOST_STATE_ACTIVE,
    HOST_STATE_LOST,
    host_lost_after_seconds,
    STATE_HIBERNATED,
    STATE_RUNNING,
    STATE_STARTING,
    SeatHost,
    SeatRecord,
    SeatRegistry,
    configured_hosts,
    get_seat_registry,
    is_released,
    snapshot_version_stamp,
)
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)


class NoSeatHostError(RuntimeError):
    """No active host is registered that can take the seat."""


class SeatPlacementUnavailable(RuntimeError):
    """A registry read placement needs failed; no start was sent, so the wake can be retried."""


_UNREAD: Any = object()  # an owner host the caller has not read yet


Candidate = Tuple[SeatBackend, str]


def _firecracker_host(host: SeatHost, *, timeout_seconds: int, token: str) -> FirecrackerSeatBackend:
    backend = FirecrackerSeatBackend(base_url=host.agent_url, timeout_seconds=timeout_seconds, token=token)
    backend.registry_host_id = host.host_id
    backend.registry_agent_url = host.agent_url.rstrip("/")
    return backend


# One backend per substrate a host row may name (``SeatHost.substrate``): the
# fleet builds each host's backend from here, so a host that runs its seats
# some other way is a row naming its substrate and one entry in this table.
HOST_BACKENDS: Dict[str, Callable[..., SeatBackend]] = {"firecracker": _firecracker_host}


class Placement(NamedTuple):
    """Where a start may go, best first, each host with the version to hint at.

    ``first`` is tried as it is; ``then`` (when set) is called only once
    every one of those has passed the start on, and its hosts are tried
    after them. Ranking hosts by load reads every host's shelf, so the
    fallbacks a start almost never needs are not ranked until it does.
    """

    first: List[Candidate]
    then: Optional[Callable[[], List[Candidate]]] = None

    def empty(self) -> bool:
        return not self.first and self.then is None

    def all(self) -> List[Candidate]:
        """Every candidate, the fallbacks ranked now."""
        return self.first + (self.then() if self.then is not None else [])


SENT_STARTS_KEY = "motet:seats:inflight:{host}"
# When each stray seat (a seat a host runs that no record names) was first seen, per host: seat id -> epoch.
STRAYS_KEY = "motet:seats:strays:{host}"
STRAYS_KEY_TTL_SECONDS = 86400
# Strays stopped on one host in one reconcile pass, at most: a pass's stops run one after another.
STRAYS_STOPS_PER_PASS = 4
# From this many strays, when they are most of what a host runs, none is stopped and an operator decides.
STRAYS_HOLD_AT = 3
PLACEMENT_LOCK_KEY = scoped_lock_key(None, "seats:placement")
_PLACEMENT_LOCK_WAIT_S = 2.0


class SentStarts:
    """Seat starts sent to a host and not yet answered, shared by every platform member.

    One sorted set per host (``motet:seats:inflight:{host}``, the member a
    seat id scored by when its entry lapses): a start is added before its
    call to the host agent and removed when the call answers. ``placement``
    is the short cross-member lock ranking and reserving share. When Valkey
    cannot be reached the count falls back to this process's own starts and
    placement goes ahead unlocked: a skew, never a refused wake (the host's
    admission cap still holds).
    """

    def __init__(self, *, ttl_seconds: int) -> None:
        self.ttl = int(ttl_seconds)
        self._local: Dict[str, Tuple[str, float]] = {}

    @staticmethod
    def _client() -> Any:
        # Portal-aware: on a command portal every call awaits on the worker's
        # loop instead of holding it (a placement runs in a command body).
        from motet.core.distributed.redis_manager import get_portal_redis_client

        return get_portal_redis_client("seat_fleet")

    def add(self, seat_id: str, host_id: str) -> None:
        previous = self._local.get(seat_id)
        self._local[seat_id] = (host_id, time.time())
        try:
            client = self._client()
            if previous is not None and previous[0] != host_id:
                client.zrem(SENT_STARTS_KEY.format(host=previous[0]), seat_id)
            key = SENT_STARTS_KEY.format(host=host_id)
            client.zadd(key, {seat_id: time.time() + self.ttl})
        except Exception as exc:
            logger.warning("seat_fleet_sent_start_unrecorded", seat_id=seat_id, host_id=host_id, error=str(exc))
            return
        try:
            # Entries of a member that died between its start and its answer have lapsed: trim them.
            client.zremrangebyscore(key, "-inf", time.time())
        except Exception as exc:
            logger.debug("seat_fleet_sent_starts_trim_skipped", host_id=host_id, error=str(exc))

    def remove(self, seat_id: str) -> None:
        previous = self._local.pop(seat_id, None)
        if previous is None:
            return
        try:
            self._client().zrem(SENT_STARTS_KEY.format(host=previous[0]), seat_id)
        except Exception as exc:
            logger.warning("seat_fleet_sent_start_unremoved", seat_id=seat_id, error=str(exc))

    def on(self, host_id: str) -> set:
        """Seat ids sent to ``host_id`` whose entries have not lapsed."""
        now = time.time()
        try:
            members = self._client().zrangebyscore(SENT_STARTS_KEY.format(host=host_id), now, "+inf") or []
            return {redis_text(m) for m in members}
        except Exception as exc:
            logger.warning("seat_fleet_sent_starts_unread", host_id=host_id, error=str(exc))
            return {s for s, (h, sent) in self._local.items() if h == host_id and sent > now - self.ttl}

    @contextmanager
    def placement(self) -> Iterator[None]:
        """The cross-member placement lock, held for a ranking and its reservation (milliseconds)."""
        lock = None
        try:
            from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

            deadline = time.monotonic() + _PLACEMENT_LOCK_WAIT_S
            while lock is None:
                lock = acquire_distributed_lock_sync("seat_fleet", PLACEMENT_LOCK_KEY, ttl_seconds=5)
                if lock is None and time.monotonic() >= deadline:
                    logger.warning("seat_fleet_placement_lock_busy", waited_s=_PLACEMENT_LOCK_WAIT_S)
                    break
                if lock is None:
                    worker_sleep(0.02)
        except Exception as exc:
            logger.warning("seat_fleet_placement_lock_unavailable", error=str(exc))
        try:
            yield
        finally:
            if lock is not None:
                try:
                    lock.release_sync()
                except Exception as exc:
                    logger.warning("seat_fleet_placement_lock_release_failed", error=str(exc))


class FirecrackerSeatFleet:
    """One Firecracker backend per registered host, addressed as one backend."""

    # A fleet is not one host; a registry lookup keyed by this lists every host.
    registry_host_id = ""
    registry_agent_url = ""

    def __init__(self, timeout_seconds: int = 300, token: str = "") -> None:
        self.timeout_seconds = int(timeout_seconds)
        self.token = (token or "").strip()
        self._backends: Dict[str, SeatBackend] = {}
        self._substrates: Dict[str, str] = {}  # host id -> the substrate its backend was built for
        # host id -> monotonic time until which it counts as unreachable: a
        # host that did not answer is tried last, and its shelf is not read
        # for load, until then. One wake reaching a stopped host then pays
        # the connect timeout once, not once per seat.
        self._unreachable: Dict[str, float] = {}
        # Starts sent that a host's shelf may not list yet, shared by every
        # platform member through Valkey: a burst places every seat before the
        # first one reaches a host's seat map, so a host's load counts them.
        # Ranking and the reservation run under the Valkey placement lock. No
        # thread lock is held across them: command bodies share the event
        # loop's thread through the portal, and a Valkey call yields to the
        # loop, where another placement would block the thread for good.
        self._sent = SentStarts(ttl_seconds=self.timeout_seconds + 30)

    UNREACHABLE_SECONDS = 60.0

    def _mark_unreachable(self, host_id: str) -> None:
        if host_id:
            self._unreachable[host_id] = time.monotonic() + self.UNREACHABLE_SECONDS
            try:
                self._registry().note_host_silent(host_id)  # starts the clock the reconcile loses a host by
            except Exception as exc:
                logger.warning("seat_fleet_silence_record_failed", host_id=host_id, error=str(exc))

    def _is_unreachable(self, host_id: str) -> bool:
        until = self._unreachable.get(host_id)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._unreachable.pop(host_id, None)
            return False
        return True

    # --- hosts ---

    def _registry(self) -> SeatRegistry:
        return get_seat_registry()

    @staticmethod
    def _placement_read(what: str, read: Callable[[], Any], **context: Any) -> Any:
        """``read()``, or ``SeatPlacementUnavailable`` when it fails: placement never reads a failed lookup as "nothing there"."""
        try:
            return read()
        except Exception as exc:
            logger.error("seat_fleet_placement_read_failed", read=what, error=str(exc), error_type=type(exc).__name__, **context)
            raise SeatPlacementUnavailable(
                f"seat placement could not read {what} ({type(exc).__name__}: {exc}); no start was sent, retry the wake"
            ) from exc

    def hosts(self) -> List[SeatHost]:
        """Every registered host, the rows the environment names among them. Two round trips, whatever their number.

        Every placement, capability and snapshot question lists the hosts,
        several times a seat start, so the listing is a read: the
        environment's hosts are compared with the rows just read, and
        written (``ensure_configured_hosts``) only when one is missing or
        has another address. Checking them with a read each on every
        listing cost about 400 host-row reads a seat start (measured on
        dev-ovh on 2026-11-19).
        """
        registry = self._registry()
        hosts = registry.list_hosts()
        urls = {host.host_id: host.agent_url for host in hosts}
        if any(urls.get(host_id) != agent_url for host_id, agent_url in configured_hosts()):
            registry.ensure_configured_hosts()
            hosts = registry.list_hosts()
        return hosts

    def backend_for(self, host: SeatHost) -> SeatBackend:
        """The per-host backend for the host's substrate (``HOST_BACKENDS``), built once per (host, url, substrate) and keyed by the host's id."""
        cached = self._backends.get(host.host_id)
        if (cached is None or cached.registry_agent_url != host.agent_url.rstrip("/")
                or self._substrates.get(host.host_id) != host.substrate):
            build = HOST_BACKENDS.get(host.substrate)
            if build is None:
                raise NoSeatHostError(f"seat host {host.host_id!r} runs its seats on {host.substrate!r}, which this platform has no backend for "
                                      f"(one of {', '.join(sorted(HOST_BACKENDS))})")
            cached = build(host, timeout_seconds=self.timeout_seconds, token=self.token)
            self._backends[host.host_id] = cached
            self._substrates[host.host_id] = host.substrate
        return cached

    def backends(self) -> Dict[str, SeatBackend]:
        return {host.host_id: self.backend_for(host) for host in self.hosts()}

    def _active_backends(self) -> List[SeatBackend]:
        return [self.backend_for(h) for h in self.hosts() if h.state == HOST_STATE_ACTIVE]

    def _default(self) -> SeatBackend:
        active = self._active_backends()
        if active:
            return active[0]
        raise NoSeatHostError("no active seat host is registered (MOTET_LIFECYCLE_FC_BASE_URL, MOTET_LIFECYCLE_FC_HOSTS, or POST /api/v1/seats/hosts)")

    @staticmethod
    def _offers_for(role: str) -> Callable[[SeatHost], bool]:
        """Whether a host offers what seats of ``role`` need (``SeatRoleSpec.needs`` against ``SeatHost.offers``)."""
        needs = SEAT_ROLES[role].needs if role in SEAT_ROLES else frozenset()
        return lambda host: needs <= set(host.offers or ())

    def _build_host(self) -> SeatBackend:
        """Where bundle disks are exported: the environment's default host, the platform's own.

        Bundle images are pushed to the deployer's build registry, which on
        EC2 is the main instance's ``localhost:5050``: a seat host cannot pull
        from it. Other hosts pull the disk from the runtime bucket. Falls back
        to the first active host when the environment names none.
        """
        pairs = configured_hosts()
        if pairs:
            host_id = pairs[0][0]
            if any(h.host_id == host_id and h.state == HOST_STATE_ACTIVE for h in self.hosts()):
                return self.backends()[host_id]
        return self._default()

    def _for_seat(self, seat_id: str) -> SeatBackend:
        """The host the seat's record names; the default host for a seat the registry does not know."""
        try:
            record = self._registry().get(seat_id)
        except Exception as exc:
            logger.warning("seat_fleet_record_lookup_failed", seat_id=seat_id, error=str(exc))
            record = None
        if record is not None and record.host_id:
            backends = self.backends()
            if record.host_id in backends:
                return backends[record.host_id]
        return self._default()

    def _stale_on(self, host_id: str) -> set:
        """Snapshot ids the host's last observation marked stale; empty when it reported nothing."""
        observation = self._placement_read(
            "the host's observation", lambda: self._registry().host_observation(host_id), host_id=host_id,
        ) or {}
        return {str(s) for s in observation.get("stale_snapshot_ids") or []}

    def _snapshot_record(self, tenant_id: str, role: str, *, instance_key: str = "") -> Optional[SeatRecord]:
        """The newest hibernated record of this tenant's role (and instance) whose host can still restore it.

        A version the host reports stale (its goldens were recut since) is
        not a reason to go there: the start would fall back to a blank, and
        a blank is placed by load.
        """
        if not tenant_id:
            return None
        hibernated: List[SeatRecord] = self._placement_read(
            "the tenant's hibernated records", lambda: self._registry().list(tenant_id=tenant_id, role=role, state=STATE_HIBERNATED),
            tenant_id=tenant_id, role=role,
        )
        records = [r for r in hibernated if r.snapshot_id and (not instance_key or r.instance_key == instance_key)]
        backends = self.backends()
        # The newest version first (its stamp, then the record's time): two
        # records of one alias re-homed together tie on time, and the older
        # version is the one the bucket has already dropped.
        for record in sorted(records, key=lambda r: (snapshot_version_stamp(r.snapshot_id), r.updated_at), reverse=True):
            host_id = record.snapshot_host or record.host_id
            if host_id not in backends or record.snapshot_id in self._stale_on(host_id):
                continue
            return record
        return None

    def _owner_host(self, owner_seat_id: str) -> Optional[str]:
        """The host a linked seat's owner runs on, by the owner's seat id (None when it names none or is not recorded)."""
        registry = self._registry()

        def _read() -> Optional[str]:
            owner = registry.get(owner_seat_id) if owner_seat_id else None
            return owner.host_id if owner is not None and owner.host_id else None

        host_id: Optional[str] = self._placement_read("the owner's record", _read, owner=owner_seat_id)
        return host_id

    def _links_routable(self, host_id: str) -> bool:
        """Whether the host's last shelf said its linked seats are reachable from other hosts."""
        observation = self._placement_read(
            "the host's observation", lambda: self._registry().host_observation(host_id), host_id=host_id,
        ) or {}
        return bool((observation.get("links") or {}).get("routable"))

    def _reachable_from(self, owner_host: str, seat_host: str) -> bool:
        """An owner reaches a linked seat on its own host always, on another only when both route links."""
        return seat_host == owner_host or (self._links_routable(owner_host) and self._links_routable(seat_host))

    def _ranked_active(self, reserve: str = "", role: str = "") -> List[SeatHost]:
        """Active hosts that offer what ``role`` needs, by load; with ``reserve``, that seat is counted on the first host before the lock is let go."""
        offers = self._offers_for(role)
        active = [h for h in self.hosts() if h.state == HOST_STATE_ACTIVE and offers(h)]
        reports = {h.host_id: self._report(h) for h in active}
        with self._sent.placement():
            ranked = sorted(active, key=lambda host: self._load(host, reports[host.host_id]))
            if reserve and ranked:
                self._sent.add(reserve, ranked[0].host_id)
        return ranked

    def _in_flight_on(self, host_id: str, listed: Optional[set]) -> int:
        """Starts sent to ``host_id`` that its shelf does not list yet (all of them when its shelf was not read)."""
        return sum(1 for seat_id in self._sent.on(host_id) if listed is None or seat_id not in listed)

    def _from_record(self, record: SeatRecord) -> Placement:
        """Where a seat with a hibernated version wakes: its host, then every other active host when the bucket has it.

        The hint rides every start so the host restores that version, pulling
        it when its shelf lacks it (a re-homed record, a host that lost its
        shelf). A draining host still serves the wakes of what only it has.
        The other hosts are ranked only when the version's host passes the
        start on.
        """
        backends = self.backends()
        hosts = {h.host_id: h for h in self.hosts()}
        home_id = record.snapshot_host or record.host_id
        home = hosts.get(home_id)
        hint = record.snapshot_id or ""
        first: List[Candidate] = []
        home_usable = home is not None and home.state != HOST_STATE_LOST and home_id in backends
        if home_usable and (home.state == HOST_STATE_ACTIVE or not record.snapshot_pushed):
            first.append((backends[home_id], hint))
        if not (record.snapshot_pushed and hint):
            return Placement(first)
        return Placement(first, lambda: [
            (backends[h.host_id], hint) for h in self._ranked_active(role=record.role) if h.host_id != home_id and h.host_id in backends
        ])

    def _candidates(
        self, seat_id: str, *, role: str, tenant_id: str = "", instance_key: str = "", owner_seat_id: str = "",
        for_tenant: Optional[str] = None, owner_host: Any = _UNREAD,
    ) -> Placement:
        """Where a start may go (``_ranked_candidates``), held to the host of the tenant's own Valkey when it has one.

        On a stack of tenant Valkey seats a tenant's seats reach its Valkey
        through their host's gateway, which proxies only to the tenant
        Valkeys on its host: every seat of a tenant the map names starts on
        that host (a blank placed by load for it included, ``for_tenant``),
        and waits for room there rather than start where it could not
        reach its data. The tenant Valkey itself is placed as any seat. A
        seat that runs keeps its host (a second copy would share its id).

        The seat's record is read once, here, and both decisions use it. A
        registry read placement needs that fails raises
        ``SeatPlacementUnavailable`` before any start is sent. A linked
        seat's caller passes the ``owner_host`` it read, and uses the same
        answer for the link afterwards.
        """
        record: Optional[SeatRecord] = self._placement_read(
            "the seat's record", lambda: self._registry().get(seat_id), seat_id=seat_id,
        )
        placed = self._ranked_candidates(seat_id, record=record, role=role, tenant_id=tenant_id, instance_key=instance_key,
                                         owner_seat_id=owner_seat_id, owner_host=owner_host)
        pinned = self._tenant_valkey_host(role, tenant_id if for_tenant is None else for_tenant)
        if pinned is None or (record is not None and record.state in (STATE_RUNNING, STATE_STARTING)):
            return placed
        backends = self.backends()
        if pinned not in backends:
            raise NoSeatHostError(f"the host of tenant {for_tenant or tenant_id!r}'s Valkey ({pinned}) is not an active seat host")
        here = [c for c in placed.first if c[0].registry_host_id == pinned]
        if here:
            return Placement(here)
        # Its version is elsewhere: this host restores it (pulling the hinted version when the bucket has it).
        hint = placed.first[0][1] if placed.first else ""
        return Placement([(backends[pinned], hint)])

    def _tenant_valkey_host(self, role: str, tenant_id: str) -> Optional[str]:
        """The host a seat of ``tenant_id`` must start on: its own Valkey's (None for a tenant the map does not name)."""
        from motet.core.distributed.tenant_keys import is_platform_tenant_id, is_usable_tenant_id
        from motet.core.distributed.tenant_valkeys import read_entry

        if role == VALKEY.name:
            return None
        if not is_usable_tenant_id(tenant_id) or is_platform_tenant_id(tenant_id):
            return None
        entry = read_entry(tenant_id)
        return (entry.host_id or None) if entry is not None else None

    def _ranked_candidates(
        self, seat_id: str, *, record: Optional[SeatRecord], role: str, tenant_id: str = "", instance_key: str = "",
        owner_seat_id: str = "", owner_host: Any = _UNREAD,
    ) -> Placement:
        """Where a start may go, best first, each with the version to hint at.

        A seat with a snapshot restores where the snapshot is: the seat's own
        hibernated record's host, else the host of the tenant's newest
        hibernated snapshot of the role (and instance); when that version is
        in the bucket, every other active host follows as a fallback and
        pulls it. A seat an owner seat dials (a workspace seat) goes
        where its owner runs, and to another host only when both hosts
        expose links on their host addresses (``links.routable`` on their
        shelves): the owner's host first, then those hosts by load. A linked
        seat whose snapshot would take it off the owner's host without that
        restores on the owner's host instead. Otherwise every active host, ordered by load: the fewest
        memory-file writes running and queued on its hibernate gate, then
        the lowest CPU demand per vCPU: its running seats plus the tenants
        whose version it holds (a tenant wakes where its version is, so
        those are wakes still to come), divided by its cores (a wake burst
        is CPU-bound, so a host with half the cores takes half the share);
        then the lowest committed ratio, then the fewest seats, then its id. Load
        is read from each host's shelf now, and from the row's last capacity
        report when a host does not answer. Fallbacks behind a seat's own
        host (the version's host, the owner's host) are ranked only when
        that host passes the start on (``Placement.then``). ``record`` is the
        seat's record as ``_candidates`` read it.
        """
        backends = self.backends()
        if record is not None and record.state in (STATE_RUNNING, STATE_STARTING) and record.host_id in backends:
            # An ensure of a seat that runs goes where it runs: the host answers
            # already_running. Placed by load it could start a second copy of
            # the seat on another host (an MCP server seat's id is fixed by its instance).
            host = next((h for h in self.hosts() if h.host_id == record.host_id), None)
            if host is not None and host.state != HOST_STATE_LOST:
                return Placement([(backends[record.host_id], "")])
        linked = bool(owner_seat_id)
        if owner_host is _UNREAD:
            owner_host = self._owner_host(owner_seat_id) if linked else None
        elif not linked:
            owner_host = None
        if owner_host not in backends:
            owner_host = None
        placed = Placement([])
        # A released record wakes where it was put away: a hibernated one from its version, a stopped one
        # on the host that holds its volume (no snapshot, so ``_from_record`` names only that host).
        if record is not None and is_released(record.state) and (record.snapshot_host or record.host_id) in backends:
            placed = self._from_record(record)
        if placed.empty():
            by_snapshot = self._snapshot_record(tenant_id, role, instance_key=instance_key)
            if by_snapshot is not None:
                placed = self._from_record(by_snapshot)
        if not placed.empty():
            if owner_host is None:
                return placed
            every = placed.all()
            reachable = [c for c in every if self._reachable_from(owner_host, c[0].registry_host_id)]
            if reachable:
                return Placement(reachable)
            # The snapshot's host cannot be reached from the owner: the
            # owner's host restores it (pulling the hinted version when the
            # bucket has it) rather than start a seat nobody can talk to.
            return Placement([(backends[owner_host], every[0][1] if every else "")])
        if owner_host is not None:
            if not self._links_routable(owner_host):
                return Placement([(backends[owner_host], "")])
            return Placement([(backends[owner_host], "")], lambda: [
                (self.backend_for(h), "") for h in self._ranked_active(role=role)
                if h.host_id != owner_host and self._links_routable(h.host_id)
            ])
        ranked = self._ranked_active(reserve=seat_id, role=role)
        if not ranked:
            needs = sorted(SEAT_ROLES[role].needs) if role in SEAT_ROLES else []
            raise NoSeatHostError(
                f"no active seat host offers what a {role} seat needs ({', '.join(needs)})" if needs else
                "no active seat host is registered (MOTET_LIFECYCLE_FC_BASE_URL, MOTET_LIFECYCLE_FC_HOSTS, or POST /api/v1/seats/hosts)"
            )
        return Placement([(self.backend_for(h), "") for h in ranked])

    def _report(self, host: SeatHost) -> Tuple[Dict[str, Any], Optional[set]]:
        """A host's admission report and the seat ids its shelf lists, from its shelf now; its row's last report and None when the shelf does not answer."""
        if not self._is_unreachable(host.host_id):
            try:
                shelf = self.backend_for(host).shelf_status()
                if shelf is None:
                    self._mark_unreachable(host.host_id)
                report = dict((shelf or {}).get("admission") or {})
                if report:
                    listed = {str(s.get("seat_id")) for s in (shelf or {}).get("seats") or [] if isinstance(s, dict)}
                    return report, listed
            except Exception as exc:
                logger.warning("seat_fleet_host_load_unavailable", host_id=host.host_id, error=str(exc))
        return dict(host.capacity or {}), None

    def _load(self, host: SeatHost, read: Optional[Tuple[Dict[str, Any], Optional[set]]] = None) -> tuple:
        """(gate work, seats and tenant versions per vCPU, committed ratio, seats, id) for one host, counting starts sent to it that it does not list yet."""
        report, listed = read if read is not None else self._report(host)
        gate = report.get("gate") or {}
        seats = int(report.get("seats") or 0) + self._in_flight_on(host.host_id, listed)
        cpus = int(report.get("host_cpus") or 0) or 1
        return (
            int(gate.get("busy") or 0) + int(gate.get("waiting") or 0),
            round((seats + int(report.get("tenant_versions") or 0)) / cpus, 3),
            float(report.get("committed_ratio") or 0.0),
            seats,
            host.host_id,
        )

    # A start that got no answer or no room passes to the next candidate.
    _PASS_NOTES = ("no_capacity", "host_unreachable")

    def _start_on(self, candidates: Placement, start: SeatStart) -> Dict[str, Any]:
        """Run a start on the candidates in order; a host that refuses for capacity or does not answer passes the start to the next."""
        return self._start_placed(candidates, start)[0]

    def _in_order(self, candidates: Placement) -> Iterator[Candidate]:
        """The candidates as a start tries them: ``first``, then ``then`` (ranked only when reached), hosts that did not answer a moment ago last.

        A host that did not answer goes last, not away: when it is the only
        one that has what the seat needs it is still tried.
        """
        def batches() -> Iterator[List[Candidate]]:
            yield candidates.first
            if candidates.then is not None:
                yield candidates.then()

        silent: List[Candidate] = []
        for batch in batches():
            for candidate in batch:
                if self._is_unreachable(candidate[0].registry_host_id):
                    silent.append(candidate)
                else:
                    yield candidate
        yield from silent

    def _start_placed(self, candidates: Placement, start: SeatStart) -> Tuple[Dict[str, Any], str]:
        """``_start_on``, also naming the host that gave the last answer. Each host gets the version to hint at."""
        seat_id = start.seat_id
        result: Dict[str, Any] = {"success": False, "error": "no candidate host"}
        answered = ""
        try:
            for backend, hint in self._in_order(candidates):
                self._sent.add(seat_id, backend.registry_host_id)
                result = backend.start_seat(start.with_hint(hint) if hint else start)
                answered = backend.registry_host_id
                if result.get("note") == "host_unreachable":
                    self._mark_unreachable(backend.registry_host_id)
                elif result.get("success"):
                    self._unreachable.pop(backend.registry_host_id, None)
                if result.get("success") or result.get("note") not in self._PASS_NOTES:
                    return result, answered
                logger.info("seat_fleet_host_passed", seat_id=seat_id, host_id=backend.registry_host_id, role=start.role, note=result.get("note"))
            return result, answered
        finally:
            # Answered, the host lists the seat (or never will): its own report counts it from here.
            self._sent.remove(seat_id)

    def _link_for_owner(self, seat_id: str, result: Dict[str, Any], seat_host: str, owner_host: Optional[str]) -> Dict[str, Any]:
        """The link as the owner must use it: the host address when the seat landed on another host than the owner's.

        The host answers both its slot address and, when links cross hosts,
        ``routable``; an owner on the same host keeps the slot address. The
        registry records what the owner is handed (without the secret). The
        link's ``proof`` goes with it: an owner dials only a link that names it.
        """
        link = result.get("link")
        if not result.get("success") or not isinstance(link, dict):
            return result
        routable = link.get("routable")
        if owner_host is not None and owner_host == seat_host:
            return {**result, "link": {k: v for k, v in link.items() if k != "routable"}}
        if not isinstance(routable, dict) or not routable.get("host"):
            logger.warning("seat_fleet_link_not_routable", seat_id=seat_id, seat_host=seat_host, owner_host=owner_host)
            return result
        handed = {**routable, **{key: link[key] for key in ("secret", "proof") if link.get(key)}}
        try:
            self._registry().set_link(seat_id, handed)
        except Exception as exc:
            logger.warning("seat_fleet_link_record_failed", seat_id=seat_id, error=str(exc))
        logger.info("seat_fleet_link_across_hosts", seat_id=seat_id, seat_host=seat_host, owner_host=owner_host, host=handed["host"], port=handed.get("port"))
        return {**result, "link": handed}

    # --- moving a tenant between hosts ---

    @staticmethod
    def _is_warm_version(record: SeatRecord) -> bool:
        """Whether the record's snapshot is a version a host wrote for this seat (pushed after a hibernate), not a golden."""
        spec = SEAT_ROLES.get(record.role)
        return bool(spec is not None and record.snapshot_id and spec.warm_version(record))

    def move_tenant(self, tenant_id: str, host_id: str = "", *, wait_seconds: float = 120.0) -> Dict[str, Any]:
        """Name a host as where a released tenant's seats wake next; their versions and volumes are pushed first.

        Runs after the tenant is released (every seat hibernated). For each
        hibernated record the source host is asked to push the version it
        names (a workspace's volume with it) and to wait for the push; the
        record is then re-homed to the target, which pulls on the wake.
        Without ``host_id`` the least loaded active host is the target. A
        seat whose push fails stays where it is and is reported.
        """
        registry = self._registry()
        hosts = {h.host_id: h for h in self.hosts()}
        backends = self.backends()
        if host_id:
            target = hosts.get(host_id)
            if target is None:
                raise NoSeatHostError(f"no seat host {host_id!r} is registered")
            if target.state != HOST_STATE_ACTIVE:
                raise NoSeatHostError(f"seat host {host_id!r} is {target.state}; it takes no seats")
        else:
            ranked = self._ranked_active()
            if not ranked:
                raise NoSeatHostError("no active Firecracker host is registered")
            target = ranked[0]
        report: Dict[str, Any] = {"tenant_id": tenant_id, "target": target.host_id, "moved": [], "stayed": [], "running": [], "errors": {}}
        for record in registry.list(tenant_id=tenant_id):
            # A released record moves: a hibernated one with its version, a stopped one (no version) with its volume.
            if not is_released(record.state):
                report["running"].append(record.seat_id)
                continue
            if record.host_id == target.host_id:
                report["stayed"].append(record.seat_id)
                continue
            source = backends.get(record.snapshot_host or record.host_id)
            if source is None:
                report["errors"][record.seat_id] = f"its host {record.snapshot_host or record.host_id!r} is not registered"
                continue
            # A role whose state is its volume (a workspace, a tenant Valkey) moves it too.
            volume_id = volume_for(record)
            # A version the bucket already has (a warm workspace's volume
            # went with it) needs no host to push it; its host may not even
            # have it any more after an earlier move.
            snapshot_id = record.snapshot_id if self._is_warm_version(record) and not record.snapshot_pushed else ""
            if record.snapshot_pushed and self._is_warm_version(record):
                volume_id = ""
            if snapshot_id or volume_id:
                # Sealed under the seat's shelf key, which the record holds.
                answer = source.push_snapshot(snapshot_id, volume_id=volume_id, wait_seconds=wait_seconds, record=record)
                if not answer.get("success"):
                    report["errors"][record.seat_id] = str(answer.get("error") or answer.get("note") or "push failed")
                    continue
                if snapshot_id and not answer.get("pushed"):
                    report["errors"][record.seat_id] = f"version {snapshot_id} is not in the bucket yet ({answer.get('note') or 'push pending'})"
                    continue
                if volume_id and not answer.get("volume_pushed"):
                    report["errors"][record.seat_id] = f"volume {volume_id} is not in the bucket yet ({answer.get('note') or 'push pending'})"
                    continue
            if registry.rehome(record.seat_id, target.host_id, pushed=True if snapshot_id else None) is None:
                # It woke (or went) while its version was being pushed: it is
                # not hibernated any more, so it stays where it is.
                report["errors"][record.seat_id] = "no longer hibernated when its version was in the bucket; left where it is"
                continue
            report["moved"].append(record.seat_id)
        logger.info("seat_fleet_tenant_moved", tenant_id=tenant_id, target=target.host_id, moved=len(report["moved"]), errors=len(report["errors"]))
        return report

    # --- SeatBackend protocol: starts are placed, actions on a seat go to its host ---

    capabilities = FirecrackerSeatBackend.capabilities | {Capability.PLACE_BY_LOAD, Capability.MULTI_HOST}

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        """Place the start and run it on the hosts in order (``_candidates``); a linked seat's link is handed to its owner.

        A blank placed by load (``by_load``) goes wherever there is room,
        whatever host holds the tenant's version. A bundle seat on a new
        pin is re-minted on the host its record names before the start is
        placed, since placement would otherwise send it to the host that
        holds the old pin's version.
        """
        if start.role == WORKER.name:
            tenant = "" if start.blank and start.by_load else start.tenant_id
            return self._start_on(self._candidates(start.seat_id, role=WORKER.name, tenant_id=tenant,
                                                   for_tenant=start.tenant_id), start)
        if start.role == BUNDLE.name:
            return self._start_bundle(start)
        if start.role == MCP_SERVER.name:
            # Reached on its stream link, through Valkey: no owner's host holds it to a place.
            return self._start_on(
                self._candidates(start.seat_id, role=MCP_SERVER.name, tenant_id=start.tenant_id,
                                 instance_key=str(start.option("instance_key") or "")), start,
            )
        if start.role == WORKSPACE.name:
            owner = str(start.option("owner_seat_id") or "")
            owner_host = self._owner_host(owner)
            result, host = self._start_placed(
                self._candidates(start.seat_id, role=WORKSPACE.name, tenant_id=start.tenant_id, owner_seat_id=owner,
                                 owner_host=owner_host), start,
            )
            return self._link_for_owner(start.seat_id, result, host, owner_host)
        # A side seat (media, the device broker) restores its own warm version only:
        # the tenant's other seats of the role are other seats.
        instance_key = start.seat_id if start.spec.side else ""
        return self._start_on(
            self._candidates(start.seat_id, role=start.role, tenant_id=start.tenant_id, instance_key=instance_key), start,
        )

    def _start_bundle(self, start: SeatStart) -> Dict[str, Any]:
        """Start the seat on its new pin and class: one on another pin or class is re-minted on its own host first, then placed afresh."""
        from motet.core.distributed.seats.backends_firecracker import remint_bundle_seat_on_new_pin
        from motet.core.bundles.hosting import bundle_packages_disk_name

        # Routed to the seat's host (``discard_seat``), before placement
        # would send the start to the host that holds the old pin's version.
        reminted = remint_bundle_seat_on_new_pin(
            self, start.seat_id, start.tenant_id, bundle_packages_disk_name(str(start.option("image_ref") or "")),
            size_class=str(start.option("size_class") or ""),
        )
        if reminted is not None and not reminted.get("success"):
            return reminted
        result, _host = self._start_placed(
            # Its own warm version only: the tenant's other bundle seats are other seats.
            self._candidates(start.seat_id, role=BUNDLE.name, tenant_id=start.tenant_id, instance_key=start.seat_id), start,
        )
        if reminted is not None and result.get("success"):
            result["reminted"] = str(reminted.get("reminted") or "image_changed")
        return result

    def seat_capabilities(self, seat_id: str) -> frozenset:
        """What the host the seat's record names provides; the fleet's own set says only what placement adds."""
        return frozenset(self._for_seat(seat_id).seat_capabilities(seat_id))

    def hibernate_seat(
        self, seat_id: str, tenant_id: str, *, force: bool = False, quiesce_wait_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        if quiesce_wait_seconds is None:
            return self._for_seat(seat_id).hibernate_seat(seat_id, tenant_id, force=force)
        return self._for_seat(seat_id).hibernate_seat(seat_id, tenant_id, force=force,
                                                      quiesce_wait_seconds=quiesce_wait_seconds)

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        return self._for_seat(seat_id).stop_seat(seat_id, timeout_seconds, tenant_id=tenant_id, force=force)

    def restart_seat(self, seat_id: str) -> Dict[str, Any]:
        return self._for_seat(seat_id).restart_seat(seat_id)

    def discard_seat(self, seat_id: str, volume_id: str = "") -> Dict[str, Any]:
        """Stop a seat and forget its snapshots and volume, on the host its record names."""
        return self._for_seat(seat_id).discard_seat(seat_id, volume_id)

    def running_link(self, seat_id: str) -> Optional[Dict[str, Any]]:
        """Asked of the host the seat's record names only: a seat the registry does not place is not running anywhere it knows."""
        try:
            record = self._registry().get(seat_id)
        except Exception as exc:
            logger.warning("seat_fleet_running_link_lookup_failed", seat_id=seat_id, error=str(exc))
            return None
        if record is None or not record.host_id:
            return None
        backend = self.backends().get(record.host_id)
        if backend is None:
            logger.warning("seat_fleet_running_link_host_unknown", seat_id=seat_id, host_id=record.host_id)
            return None
        return backend.running_link(seat_id)

    def seat_log_tail(self, seat_ids: List[str], *, after: float = 0.0, limit: int = 500) -> List[Dict[str, Any]]:
        """The default host's tail; ``backends()`` answers per host, which is how the log reader asks."""
        return self._default().seat_log_tail(seat_ids, after=after, limit=limit)

    def push_snapshot(self, snapshot_id: str = "", *, volume_id: str = "", wait_seconds: float = 0.0,
                      record: Any = None) -> Dict[str, Any]:
        """Push from the host whose record names the snapshot (``move_tenant`` asks each source host itself).

        The push is sealed under the shelf key of the record that names the snapshot.
        """
        backends = self.backends()
        named = ""
        try:
            if record is None and snapshot_id:
                record = next((r for r in self._registry().list(state=STATE_HIBERNATED) if r.snapshot_id == snapshot_id),
                              None)
            named = (record.snapshot_host or record.host_id) if record is not None else ""
        except Exception as exc:
            logger.warning("seat_fleet_push_lookup_failed", snapshot_id=snapshot_id, error=str(exc))
        backend = backends.get(named) or self._default()
        return backend.push_snapshot(snapshot_id, volume_id=volume_id, wait_seconds=wait_seconds, record=record)

    # --- shelf questions ---

    def _snapshot_answers(self, tenant_id: str, role: str) -> Iterable[Optional[str]]:
        """Each host's answer for the tenant's hibernated snapshot of a role; a lost host answers only for versions in the bucket."""
        backends = self.backends()
        for host in self.hosts():
            if host.host_id not in backends:
                continue
            if host.state != HOST_STATE_LOST:
                backend = backends[host.host_id]
                yield backend.tenant_snapshot_id(tenant_id)
                continue
            # A list that fails raises: a lost host's pushed version is not "no snapshot", which would wake the seat blank.
            hibernated: List[SeatRecord] = self._placement_read(
                "the tenant's hibernated records", lambda: self._registry().list(tenant_id=tenant_id, role=role, state=STATE_HIBERNATED),
                tenant_id=tenant_id, role=role, host_id=host.host_id,
            )
            pushed = [r for r in hibernated if r.snapshot_id and r.snapshot_pushed and (r.snapshot_host or r.host_id) == host.host_id]
            yield max(pushed, key=lambda r: r.updated_at).snapshot_id if pushed else None

    def tenant_snapshot_id(self, tenant_id: str) -> Optional[str]:
        return self._first_answer(self._snapshot_answers(tenant_id, "worker"))

    @staticmethod
    def _first_answer(answers: Iterable[Optional[str]]) -> Optional[str]:
        for answer in answers:
            if answer:
                return answer
        return None

    def forget_snapshot(self, snapshot_id: str, volume_id: str = "") -> Dict[str, Any]:
        """Forget on the host whose record names the snapshot; on every host when none does."""
        backends = self.backends()
        try:
            named = {
                r.snapshot_host or r.host_id
                for r in self._registry().list(state=STATE_HIBERNATED)
                if r.snapshot_id == snapshot_id
            }
        except Exception as exc:
            logger.warning("seat_fleet_forget_lookup_failed", snapshot_id=snapshot_id, error=str(exc))
            named = set()
        targets = [backends[h] for h in sorted(named) if h in backends] or list(backends.values())
        last: Dict[str, Any] = {"success": True, "note": "not_on_shelf", "snapshot_id": snapshot_id}
        for backend in targets:
            last = backend.forget_snapshot(snapshot_id, volume_id=volume_id)
            if last.get("success") and last.get("note") != "not_on_shelf":
                return last
        return last

    def forget_tenant_snapshot(self, tenant_id: str) -> None:
        for backend in self.backends().values():
            backend.forget_tenant_snapshot(tenant_id)

    def build_bundle_disk(self, oci_image_ref: str, *, size_class: str = "", packages_only: bool = False) -> Dict[str, Any]:
        return self._build_host().build_bundle_disk(oci_image_ref, size_class=size_class, packages_only=packages_only)

    def vault_mode(self) -> str:
        return self._default().vault_mode()

    def running_seat_ids(self) -> Optional[List[str]]:
        """Every host's running seats together; None when any host cannot say (unknown is never "nothing runs").

        A lost host counts as running nothing: its seats were retired, and a
        roster row one of them still advertises (a partition, not a death)
        is a ghost, so a wake starts the tenant's seats elsewhere.
        """
        seen: List[str] = []
        lost = {h.host_id for h in self.hosts() if h.state == HOST_STATE_LOST}
        for host_id, backend in self.backends().items():
            if host_id in lost:
                continue
            ids = backend.running_seat_ids()
            if ids is None:
                return None
            for seat_id in ids:
                if seat_id not in seen:
                    seen.append(seat_id)
        return seen

    def shelf_status(self) -> Optional[Dict[str, Any]]:
        """The default host's shelf; per-host shelves come from ``backends()``."""
        return self._default().shelf_status()

    def observe_host(self) -> Optional[Dict[str, Any]]:
        """A fleet has no single observation; the reconcile observes each host."""
        return None

    # --- reconcile ---

    def observe_seat_hosts(self) -> Dict[str, bool]:
        """Record every non-lost host's observation now; {host_id: answered}. See ``SeatRegistryHooks.observe_seat_hosts``."""
        lost = {h.host_id for h in self.hosts() if h.state == HOST_STATE_LOST}
        answered: Dict[str, bool] = {}
        for host_id, backend in self.backends().items():
            if host_id in lost:
                continue
            try:
                answered.update(backend.observe_seat_hosts())
            except Exception as exc:
                logger.warning("seat_fleet_observe_failed", host_id=host_id, error=str(exc))
                answered[host_id] = False
        return answered

    def reconcile_seat_registry(self, *, act: bool = True) -> Optional[Dict[str, Any]]:
        """Reconcile every host and refresh each host row from what its shelf answered.

        None only when no host answered. A host that did not answer is
        listed under ``unanswered``; its records are left alone.
        """
        registry = self._registry()
        reports: Dict[str, Dict[str, Any]] = {}
        unanswered: List[str] = []
        hosts = {h.host_id: h for h in self.hosts()}
        backends = self.backends()
        shelf_ids: Dict[str, List[str]] = {}
        for host_id, backend in backends.items():
            report = backend.reconcile_seat_registry(act=act)
            if report is None:
                unanswered.append(host_id)
                if act:
                    registry.note_host_silent(host_id)
                continue
            reports[host_id] = report
            self._unreachable.pop(host_id, None)
            observation = registry.host_observation(host_id) or {}
            if isinstance(observation.get("snapshot_ids"), list):
                shelf_ids[host_id] = observation["snapshot_ids"]
            try:
                registry.refresh_host(host_id, stamp=observation.get("stamp"), capacity=observation.get("admission"),
                                      hardware=observation.get("hardware"), substrate=observation.get("substrate"),
                                      offers=observation.get("offers"))
                if act:
                    registry.note_host_answered(host_id)
                    host = hosts.get(host_id)
                    if host is not None and host.fence:
                        report["fenced"] = self._fence(host_id, backend, report)
                    elif host is not None:
                        strays = self._stop_strays(host_id, backend, report)
                        if strays:
                            report["strays"] = strays
            except Exception as exc:
                logger.warning("seat_fleet_host_refresh_failed", host_id=host_id, error=str(exc))
        lost: Dict[str, Any] = {}
        if act and reports:
            lost = self._lose_silent_hosts(unanswered, answered=list(reports))
        if not reports:
            return None
        shelves = {h: r.pop("warm_snapshots") for h, r in reports.items() if isinstance(r.get("warm_snapshots"), list)}
        inventory: Dict[str, Any] = {}
        uncopied: List[str] = []
        if act and shelves:
            # catalog.seat_snapshots follows what the answering shelves and the bucket hold.
            # The bucket is listed once a pass: the inventory and the records below read the same listing.
            from motet.core.distributed.seats.snapshot_record import bucket_manifests, sync_inventory

            bucket = bucket_manifests()
            try:
                inventory = sync_inventory(shelves, registry=registry, bucket=bucket, list_bucket=False)
            except Exception as exc:
                logger.warning("seat_snapshot_inventory_sync_failed", error=str(exc), error_type=type(exc).__name__)
                inventory = {"error": str(exc)}
            if bucket is not None and shelf_ids:
                # A host that collected a version dropped the bucket's copy too: a record still naming it goes.
                try:
                    uncopied = registry.retire_hibernated_without_copy(shelf_ids, bucket)
                except Exception as exc:
                    logger.warning("seat_hibernated_without_copy_failed", error=str(exc), error_type=type(exc).__name__)
        usage: Dict[str, Any] = {}
        if act:
            # audit.seat_usage: runs whose stop never reached the record are closed.
            try:
                from motet.core.cost.seat_usage_record import close_lost_runs

                usage = close_lost_runs(registry)
            except Exception as exc:
                logger.warning("seat_usage_close_failed", error=str(exc), error_type=type(exc).__name__)
                usage = {"error": str(exc)}
        merged: Dict[str, Any] = {"hosts": reports, "host_count": len(reports), "unanswered": unanswered}
        if inventory:
            merged["inventory"] = inventory
        if uncopied:
            merged["hibernated_without_copy"] = uncopied
        if usage.get("closed") or usage.get("error"):
            merged["usage"] = usage
        if lost:
            merged["lost"] = lost
        for key in ("missing_on_host", "unknown_to_registry", "orphans", "orphans_terminated", "retired", "rows_removed"):
            values = [v for r in reports.values() for v in (r.get(key) or [])]
            if values or any(key in r for r in reports.values()):
                merged[key] = values
        merged["running_on_host"] = sum(int(r.get("running_on_host") or 0) for r in reports.values())
        return merged

    # --- hosts that stop answering ---

    def _lose_silent_hosts(self, unanswered: List[str], *, answered: List[str]) -> Dict[str, Any]:
        """Declare lost every host silent past the threshold, when an active host answered this pass.

        With nothing else answering there is nowhere to wake the tenants,
        and the silence is as likely the platform's own network: the host
        is left alone. A lost host's running seats are retired and their
        roster rows removed at once, so routing stops sending them work and
        the tenants' next wakes go elsewhere; running seats on other hosts
        that they owned are stopped.
        """
        registry = self._registry()
        hosts = {h.host_id: h for h in registry.list_hosts()}
        if not any(hosts.get(h) is not None and hosts[h].state == HOST_STATE_ACTIVE for h in answered):
            return {}
        threshold = host_lost_after_seconds()
        now = time.time()
        out: Dict[str, Any] = {}
        for host_id in unanswered:
            host = hosts.get(host_id)
            if host is None or host.state == HOST_STATE_LOST or not host.silent_since:
                continue
            if now - host.silent_since < threshold:
                continue
            result = registry.lose_host(host_id)
            result["rows_removed"] = self._remove_rows(result["retired"])
            stopped: List[str] = []
            for seat_id in result["owned_elsewhere"]:
                try:
                    if self._for_seat(seat_id).stop_seat(seat_id).get("success"):
                        stopped.append(seat_id)
                except Exception as exc:
                    logger.warning("seat_fleet_owned_stop_failed", seat_id=seat_id, error=str(exc))
            result["owned_stopped"] = stopped
            out[host_id] = result
            logger.warning("seat_fleet_host_lost", host_id=host_id, silent_for=round(now - host.silent_since), **{k: len(v) for k, v in result.items()})
        return out

    @staticmethod
    def _remove_rows(seat_ids: List[str]) -> List[str]:
        """Roster rows of retired seats: routing must not see them."""
        removed: List[str] = []
        if not seat_ids:
            return removed
        try:
            from motet.core.distributed.worker_readiness import get_readiness_service

            readiness = get_readiness_service()
            rows = readiness.get_all_workers()
        except Exception as exc:
            logger.warning("seat_fleet_rows_unreadable", error=str(exc))
            return removed
        for seat_id in seat_ids:
            if seat_id in rows:
                try:
                    readiness.remove_worker(seat_id)
                    removed.append(seat_id)
                except Exception as exc:
                    logger.warning("seat_fleet_row_remove_failed", seat_id=seat_id, error=str(exc))
        return removed

    def _fence(self, host_id: str, backend: Any, report: Dict[str, Any]) -> Dict[str, Any]:
        """A lost host answered: stop every seat it runs that the registry does not know, then let it take seats.

        Its tenants may already run elsewhere; a seat that kept running
        through the silence (a partition, an agent that came back) must not
        serve beside its replacement. A workspace or tenant Valkey is
        stopped by ``_fence_volume_seat`` (its volume ``kept`` or
        ``forked``). The fence stays up when a stop fails.
        """
        registry = self._registry()
        running = set(backend.running_seat_ids() or [])
        known = {r.seat_id for r in registry.list(host_id=host_id) if not is_released(r.state)}
        stopped: List[str] = []
        failed: List[str] = []
        kept: List[str] = []
        forked: List[str] = []
        for seat_id in sorted(running - known):
            try:
                if _keeps_state(seat_id):
                    answer, held = self._fence_volume_seat(registry, host_id, backend, seat_id)
                    if answer.get("success"):
                        (kept if held else forked).append(seat_id)
                else:
                    answer = backend.stop_seat(seat_id)
            except Exception as exc:
                logger.warning("seat_fleet_fence_stop_failed", host_id=host_id, seat_id=seat_id, error=str(exc),
                               error_type=type(exc).__name__)
                answer = {"success": False}
            (stopped if answer.get("success") else failed).append(seat_id)
        self._remove_rows(stopped)
        if not failed:
            registry.unfence_host(host_id)
        logger.warning("seat_fleet_host_fenced", host_id=host_id, stopped=stopped, failed=failed, kept=kept, forked=forked)
        return {"stopped": stopped, "failed": failed, "kept": kept, "forked": forked, "lifted": not failed}

    @staticmethod
    def _fence_volume_seat(registry: SeatRegistry, host_id: str, backend: Any, seat_id: str) -> Tuple[Dict[str, Any], bool]:
        """Stop a workspace or tenant Valkey a fenced host runs that no running record of it names: ``(answer, kept)``.

        The host's stop alone (``stop_stray``): no record is written. Who
        owns the volume next decides how:

        - No record under the id, or one released on this host: nothing has
          woken the seat since the loss, so this host's copy is the newest.
          The host holds the volume and pushes it (``keep_volume``); the push
          is noted on the volume's seal, so the seat's next wake opens this
          copy, from this host's disk or pulled from the bucket elsewhere.
        - A record on another host: a replacement woke from the bucket's copy
          and owns the volume. This copy is a fork. It is stopped without a
          hold or a push (a held copy could be opened by a later wake here;
          a push could take the generation the replacement's release pushes
          at) and logged at error with the volume id; the host's volume gc
          drops it after its grace unless an operator takes it first.

        A record that cannot be read raises: nothing is stopped.
        """
        record = registry.get(seat_id)
        if record is not None and record.host_id != host_id:
            answer = backend.stop_stray(seat_id)
            if answer.get("success"):
                logger.error("seat_fleet_fence_volume_forked", host_id=host_id, seat_id=seat_id,
                             volume_id=volume_for(record), owner_host=record.host_id, owner_state=record.state,
                             reason="a replacement owns the volume: this host's copy is left to its volume gc")
            return answer, False
        answer = backend.stop_stray(seat_id, keep_volume=True)
        if not answer.get("success"):
            return answer, True
        push = answer.get("volume_push") if isinstance(answer.get("volume_push"), dict) else {}
        volume_id = str(push.get("volume_id") or answer.get("volume_id") or "")
        state = str(push.get("state") or "")
        if volume_id and state in ("queued", "unchanged"):
            note_volume_push(registry, volume_id, state, int(push.get("gen") or 0))
        else:
            logger.error("seat_fleet_fence_volume_not_pushed", host_id=host_id, seat_id=seat_id, volume_id=volume_id or None,
                         outcome=answer.get("outcome"), push=state or None,
                         reason="held on this host only: a wake elsewhere opens the bucket's older copy")
        return answer, True

    # --- seats no record names ---

    def _stop_strays(self, host_id: str, backend: Any, report: Dict[str, Any]) -> Dict[str, Any]:
        """Stop the seats ``host_id`` runs that no record names, once two passes past the grace have seen them.

        After the platform Valkey is lost no running record or lease is
        rebuilt: the hosts' seats keep running, refused by the vault and the
        gateway, and a tenant's next wake starts a new worker beside the old
        one. A start the platform gave up on that the host finished late is
        the same. A stray is a seat in this pass's observation
        (``running_seat_ids``) that is not a start any member has in flight
        (``SentStarts``), that no record of this host names unless released,
        and that this pass did not stop as an orphan.

        - Only a role that keeps no state of its own is stopped; a workspace,
          a tenant Valkey or a role that cannot be told is reported under
          ``kept`` and left running.
        - A stray is stopped on a pass at least ``RECONCILE_GRACE_SECONDS``
          after its first sighting, and only after its record is read again
          and does not name it running here (the host index can lag a record).
        - The stop is the host's alone (``stop_stray``): a record under the
          id (a version rebuilt as hibernated, a replacement elsewhere) is
          left as it is, and so is the roster (the ghost-row pass removes a
          row once the host no longer runs the seat).
        - At most ``STRAYS_STOPS_PER_PASS`` a host each pass. When strays are
          most of what a host runs (``STRAYS_HOLD_AT`` or more), nothing is
          stopped and ``seat_fleet_strays_held`` is logged at error: a lost
          platform Valkey and a process reading the wrong one look the same
          from here, so an operator decides.
        - A registry, in-flight set or strays store that cannot be read stops
          nothing.

        ``{}`` when there is no stray.
        """
        running = {str(seat_id) for seat_id in report.get("running_seat_ids") or [] if seat_id}
        if not running:
            self._strays_seen(host_id, [])
            return {}
        try:
            in_flight = self._in_flight_strict(host_id)
            registry = self._registry()
            known = {r.seat_id for r in registry.list(host_id=host_id) if not is_released(r.state)}
        except Exception as exc:
            logger.warning("seat_fleet_strays_unread", host_id=host_id, error=str(exc), error_type=type(exc).__name__)
            return {}
        unknown = running - known - in_flight - set(report.get("orphans_terminated") or [])
        if not unknown:
            self._strays_seen(host_id, [])
            return {}
        kept = sorted(s for s in unknown if _keeps_state(s))
        seen = sorted(s for s in unknown if not _keeps_state(s))
        due = self._strays_seen(host_id, seen)
        if len(seen) >= STRAYS_HOLD_AT and 2 * len(seen) > len(running):
            logger.error("seat_fleet_strays_held", host_id=host_id, strays=len(seen), running=len(running),
                         seen=seen, reason="most of what the host runs has no record: stopping none")
            return {"seen": seen, "kept": kept, "stopped": [], "failed": [], "held": True}
        stopped: List[str] = []
        failed: List[str] = []
        for seat_id in due[:STRAYS_STOPS_PER_PASS]:
            try:
                record = registry.get(seat_id)
            except Exception as exc:
                logger.warning("seat_fleet_stray_unread", host_id=host_id, seat_id=seat_id, error=str(exc))
                continue
            if record is not None and record.host_id == host_id and not is_released(record.state):
                continue  # named here after all (the host index lagged the record)
            try:
                answer = backend.stop_stray(seat_id)
            except Exception as exc:
                logger.warning("seat_fleet_stray_stop_failed", host_id=host_id, seat_id=seat_id, error=str(exc))
                failed.append(seat_id)
                continue
            (stopped if answer.get("success") else failed).append(seat_id)
        self._strays_forget(host_id, stopped)
        log = logger.warning if stopped or failed else logger.info
        log("seat_fleet_strays", host_id=host_id, seen=seen, kept=kept, stopped=stopped, failed=failed)
        return {"seen": seen, "kept": kept, "stopped": stopped, "failed": failed}

    @staticmethod
    def _in_flight_strict(host_id: str) -> set:
        """Starts any member has sent ``host_id`` and not had answered; raises when the set cannot be read."""
        members = SentStarts._client().zrangebyscore(SENT_STARTS_KEY.format(host=host_id), time.time(), "+inf") or []
        return {redis_text(m) for m in members}

    def _strays_seen(self, host_id: str, seen: List[str]) -> List[str]:
        """Note this pass's strays on ``host_id`` and forget the rest; the ones first seen a grace ago or more.

        Empty when the store cannot be read or written: a stray is stopped
        only on a sighting the store remembers.
        """
        key = STRAYS_KEY.format(host=host_id)
        now = time.time()
        try:
            client = SentStarts._client()
            first = {redis_text(k): float(redis_text(v) or 0) for k, v in (client.hgetall(key) or {}).items()}
            gone = [s for s in first if s not in seen]
            if gone:
                client.hdel(key, *gone)
            new = {s: str(now) for s in seen if s not in first}
            if new:
                client.hset(key, mapping=new)
            if seen:
                client.expire(key, STRAYS_KEY_TTL_SECONDS)
        except Exception as exc:
            logger.warning("seat_fleet_strays_store_failed", host_id=host_id, error=str(exc), error_type=type(exc).__name__)
            return []
        grace = SeatRegistry.RECONCILE_GRACE_SECONDS
        return [s for s in seen if s in first and now - first[s] >= grace]

    @staticmethod
    def _strays_forget(host_id: str, seat_ids: List[str]) -> None:
        if not seat_ids:
            return
        try:
            SentStarts._client().hdel(STRAYS_KEY.format(host=host_id), *seat_ids)
        except Exception as exc:
            logger.warning("seat_fleet_strays_forget_failed", host_id=host_id, error=str(exc))


def _keeps_state(seat_id: str) -> bool:
    """Whether a seat of this id's role keeps state of its own (a volume), or its role cannot be told: never stopped as a stray."""
    spec = next((spec for spec in SEAT_ROLES.values() if seat_id.startswith(spec.prefix)), None)
    return spec is None or bool(spec.volume_state)


__all__ = ["FirecrackerSeatFleet", "NoSeatHostError"]
