"""
Motet - Seat Roles: the platform's table

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Everything the platform knows about a seat role that is not a
    backend's business, in one row per role (``SEAT_ROLES``): the id
    prefix, the name Manage shows, the host shelf a start names, the
    component the seat serves, whether it is a Taskiq worker, a side seat
    or an on-demand seat, the fields its start takes, where a tenant's
    release takes a side role (``release_order``, ``report_key``), how its
    seats are named and
    what its warm snapshot alias looks like. Seat orchestration, the fleet's
    placement, the roll, Manage's views and the seat backends read this
    table; a new role is a row here plus the backend branches that
    genuinely differ.

    ``SeatStart`` is the one shape a lifecycle backend's ``start_seat``
    takes: the role, the seat and tenant, its sizing, a snapshot hint and
    the role's own fields, checked against the role's row.

    The guest's table (``motet.core.seat.roles``: markers, preload, run,
    vault access) and the host agent's (``bake/roles.py``) are the other
    two halves of the role contract; ``tests/unit/seat/test_seat_roles.py``
    and ``tests/unit/distributed/test_seat_backend_contract.py`` keep the
    three in step.

Dependencies:
    - motet.core.workers.components: the components side seats serve
    - the registry imports this module (never the reverse): the role
      names, the role sets and the snapshot alias helpers live here
    - motet.core.utils.env: the media seat settings
    - motet_sdk.seat_resources: each size class's memory, what a bundle
      seat's runtime keeps of it and the bundle process's limit
      (``bundle_process_memory_mib``, re-exported here), the numbers
      ``motet bundle run`` uses too

Usage:
    from motet.core.distributed.seats.roles import SEAT_ROLES, SeatStart

    spec = SEAT_ROLES["bundle"]
    start = SeatStart(role="bundle", seat_id="bundle_0d84c43e84", tenant_id="acme",
                      options={"bundle_id": "hello-world", "image_ref": "ghcr.io/x@sha256:...",
                               "namespace": "hello-world"})
    backend.start_seat(start)

Notes:
    - ``VALKEY`` is a tenant's own Valkey: one seat per tenant
      (``valkey_seat_id``), no lease, its AOF on a volume. Its start's
      ``valkey_password`` goes to the guest only; its record keeps
      ``VALKEY_RECORD_FIELDS`` (the volume, the class, the address the
      host's gateway reaches), and ``SeatStart`` keeps options out of its repr.
    - An MCP server seat's record also keeps the revision of the person's
      lockbox entry its server was last started with
      (``MCP_ENTRY_REVISION_FIELD``, written by the ensure): a random id
      that says nothing of the entry's value. The idle pass compares it
      with the entry's row, and keeps when it last did
      (``MCP_ENTRY_CHECKED_AT_FIELD``) so each seat is read for once an
      interval, not once a pass.
    - ``volume_state`` marks a role whose state is its volume (a workspace, a tenant Valkey):
      the registry's reconcile keeps its hibernated record when the golden
      it names leaves the shelf, since its wake restores the current one.
    - ``motet.core.workers.worker_utils.ROLE_PREFIXES`` lists the same
      prefixes (plus ``platform_``) for the worker boot path, which cannot
      import this package; the contract test holds the two equal.
    - A worker start names a shelf of its own: ``blank`` (a seat the
      tenant then claims) or ``tenant`` (its warm version); ``SeatStart.blank``
      picks it, and is refused for any other role.
    - A workspace's record fields are ``workspace_record_fields`` on every
      backend; ``is_fresh_workspace`` reads the ``call_id`` a fresh one carries
      and ``own_workspace_id`` the ``workspace_id`` a person's own carries.
    - ``SIZE_CLASSES`` names a seat's memory and vCPUs; ``workspace_size``
      is a workspace's class and volume: the class its start names (a
      skills bundle's approved ``x-seat.size_class``), else its kind's (the
      conversation's ``medium``, a skill's ``small``), and the volume its
      class fixes (``WORKSPACE_VOLUME_BYTES``: 2, 5 or 10 GiB). A Docker
      workspace container is limited to it; a Firecracker one restores the
      class's workspace golden.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple

from motet.core.utils.env import env_int
from motet_sdk.seat_resources import (  # what a bundle seat's runtime keeps, and the bundle process's limit
    BUNDLE_RUNTIME_RESERVE_MIB,
    CLASS_MEMORY_MIB,
    bundle_process_memory_mib,
)
from motet.core.workers.components import DEVICE as DEVICE_COMPONENT, MEDIA as MEDIA_COMPONENT

WORKER_ROLE = "worker"
MCP_SERVER_ROLE = "mcp_server"
WORKSPACE_ROLE = "workspace"
# A hosted bundle's seat: a Taskiq worker for one bundle and one tenant.
BUNDLE_SEAT_ROLE = "bundle"
# A tenant's media seat: the ``media`` image, serving the core.media component.
MEDIA_SEAT_ROLE = "media"
# A tenant's device broker seat: holds its devices' links (through the device relay)
# and runs device tools' leaves on them.
DEVICE_BROKER_SEAT_ROLE = "device_broker"
# A tenant's own Valkey: its AOF on a volume, reached by its host's gateway.
VALKEY_SEAT_ROLE = "valkey"
# The size class a tenant Valkey starts in (512 MiB, maxmemory about 295 MiB: the 200 MiB left is the guest's own
# and the room an AOF rewrite's fork needs), and the classes it can run in (the host agent's bake table names
# the same, with their volumes: tests/unit/distributed/test_tenant_valkey_seats.py). ``xsmall`` (256 MiB) is
# not where one starts: at its limit a rewrite's fork left the guest too little and Valkey was killed.
VALKEY_DEFAULT_CLASS = "small"
VALKEY_CLASSES: Tuple[str, ...] = ("xsmall", "small", "medium", "large", "xlarge")
VALKEY_VOLUME_BYTES: Dict[str, int] = {"xsmall": 1 << 30, "small": 2 << 30, "medium": 4 << 30, "large": 8 << 30,
                                       "xlarge": 16 << 30}

# Host shelves write every version as ``{alias}-{unix_ts}``.
_VERSION_ID = re.compile(r"^(?P<alias>.+)-(?P<ts>\d{10,})$")


def snapshot_alias(snapshot_id: str) -> str:
    """``tenant-acme-1726400000`` → ``tenant-acme``; an unversioned name returns itself (the control plane's reading of a host's name)."""
    match = _VERSION_ID.match(snapshot_id or "")
    return match.group("alias") if match else (snapshot_id or "")


def snapshot_version_stamp(snapshot_id: str) -> int:
    """The unix stamp a versioned snapshot id ends in; 0 for an unversioned name."""
    match = _VERSION_ID.match(snapshot_id or "")
    return int(match.group("ts")) if match else 0


def warm_snapshot_alias(role: str, seat_id: str) -> str:
    """A side seat's own warm snapshot alias on its host (``bundle-{seat_id}``, ``media-{seat_id}``)."""
    return f"{role}-{seat_id}"

ENV_MAX_MEDIA_SEATS = "MOTET_MAX_MEDIA_SEATS_PER_TENANT"
ENV_MEDIA_SEAT_JOBS = "MOTET_MEDIA_SEAT_JOBS"


def max_media_seats_per_tenant() -> int:
    """The most media seats one tenant runs (``MOTET_MAX_MEDIA_SEATS_PER_TENANT``, default 4)."""
    return max(1, env_int(ENV_MAX_MEDIA_SEATS, 4))


def media_seat_jobs() -> int:
    """How many media jobs one media seat runs at once (``MOTET_MEDIA_SEAT_JOBS``, default 2: its vCPUs)."""
    return max(1, env_int(ENV_MEDIA_SEAT_JOBS, 2))


def media_seat_ids(tenant_id: str, count: int) -> List[str]:
    """The ids of ``tenant_id``'s first ``count`` media seats: stable, so an ensure, a release and the roll find them."""
    return [
        "media_" + hashlib.sha256(f"{tenant_id}:media:{index}".encode("utf-8")).hexdigest()[:10]
        for index in range(count)
    ]


def device_broker_seat_id(tenant_id: str) -> str:
    """The id of ``tenant_id``'s device broker seat: stable, so an ensure, a release and the roll find it."""
    return "broker_" + hashlib.sha256(f"{tenant_id}:device_broker:0".encode("utf-8")).hexdigest()[:10]


def valkey_seat_id(tenant_id: str) -> str:
    """The id of ``tenant_id``'s Valkey seat: stable, so every ensure, the roll and the map find the one seat."""
    return "valkey_" + hashlib.sha256(f"{tenant_id}:valkey".encode("utf-8")).hexdigest()[:10]


def _media_seat_ids(tenant_id: str, domain: Any) -> List[str]:
    # The tenant's record names how many (``media_seats``), capped by MOTET_MAX_MEDIA_SEATS_PER_TENANT.
    return media_seat_ids(tenant_id, min(max(1, int(getattr(domain, "media_seats", 1) or 1)), max_media_seats_per_tenant()))


@dataclass(frozen=True)
class SeatRoleSpec:
    """One seat role as the platform sees it."""

    name: str
    # Every seat id of the role starts with it (``worker_utils.ROLE_PREFIXES``).
    prefix: str
    # What Manage calls the role.
    label: str
    # The host shelf a start names (a worker start names ``blank`` or ``tenant``).
    shelf: str
    # The component its seats serve; "" for a seat no command is routed to.
    component: str
    # A Taskiq worker: registers a readiness row and its record decides the tenant it serves.
    taskiq: bool
    # Started on demand for one component, beside the tenant's worker seats.
    on_demand: bool
    # Its warm snapshot is its own (``warm_snapshot_alias``), not the tenant's.
    side: bool
    # Reached over a link (an MCP server seat by the workers that call it, a workspace by its worker).
    linked: bool
    # What its seats need of a host (``SeatHost.offers``): a placement goes only to a host that offers all of it.
    needs: FrozenSet[str] = frozenset()
    # The fields a start may carry, and those it must.
    start_fields: FrozenSet[str] = frozenset()
    required_fields: FrozenSet[str] = frozenset()
    # Whether a record's snapshot is a version a host wrote for this seat, not a golden.
    warm_version: Callable[[Any], bool] = lambda record: False
    # Side roles: where a tenant's release takes them, lowest first, and the
    # key its report files them under (``SIDE_RELEASE_ROLES``).
    release_order: int = 0
    report_key: str = ""
    # Its state is its volume, not a snapshot: a wake restores the stack's current
    # golden with that volume, so the version its record names leaving a shelf
    # (a golden recut at a deploy) costs it nothing.
    volume_state: bool = False
    # On-demand roles: the tenant's seat ids and the start's sizing, from its domain record.
    seat_ids: Optional[Callable[[str, Any], List[str]]] = None
    start_options: Callable[[Any], Dict[str, Any]] = lambda domain: {}

    @property
    def noun(self) -> str:
        """The role as a seat is called in a message: "media seat", "device broker seat"."""
        return f"{self.label.lower()} seat"

    def ids_for(self, tenant_id: str, domain: Any) -> List[str]:
        if self.seat_ids is None:
            raise ValueError(f"{self.name} seats are not started per tenant on demand")
        return self.seat_ids(tenant_id, domain)


def _own_warm_version(record: Any) -> bool:
    return snapshot_alias(record.snapshot_id) == warm_snapshot_alias(record.role, record.seat_id)


WORKER = SeatRoleSpec(
    name=WORKER_ROLE, prefix="core_", label="Core", shelf="tenant", component="core", taskiq=True, on_demand=False,
    side=False, linked=False,
    warm_version=lambda record: snapshot_alias(record.snapshot_id).startswith("tenant-"),
)
MCP_SERVER = SeatRoleSpec(
    name=MCP_SERVER_ROLE, prefix="mcp_", label="MCP server", shelf="mcp_server", component="", taskiq=False,
    on_demand=False, side=False, linked=True,
    # ``bundle_disk`` and ``size_class``: an mcp bundle version's server, on the generic golden of its class;
    # ``exec_image``: its pinned image, which a Docker seat runs ("" for a remote version).
    # ``warm``: the service's ``x-seat.warm``, recorded (``mcp_server_record_fields``).
    # ``stream_link``: the seat serves its own link from Valkey streams (every MCP server seat does).
    start_fields=frozenset({"service_id", "instance_key", "bundle_disk", "size_class", "stream_link",
                            "exec_image", "warm"}),
    required_fields=frozenset({"service_id", "instance_key"}),
    warm_version=lambda record: "-i-" in snapshot_alias(record.snapshot_id),
)
WORKSPACE = SeatRoleSpec(
    name=WORKSPACE_ROLE, prefix="workspace_", label="Workspace", shelf="workspace", component="", taskiq=False,
    on_demand=False, side=False, linked=True,
    start_fields=frozenset({"image_stack", "volume_id", "workspace_key", "owner_seat_id", "conversation_id",
                            "bundle_id", "skill_name", "bundle_disk", "oci_image_ref", "call_id", "network",
                            "size_class", "workspace_id"}),
    required_fields=frozenset({"image_stack", "volume_id", "workspace_key", "owner_seat_id"}),
    warm_version=lambda record: snapshot_alias(record.snapshot_id).startswith("workspace-"),
    volume_state=True,
)
# A fresh workspace is keyed on its call: ``call:<command_id>`` in the
# conversation slot, a prefix no conversation id may take.
FRESH_WORKSPACE_SLOT_PREFIX = "call:"
# A person's own workspace is keyed on its id: ``own:<workspace_id>`` in the
# conversation slot, a prefix no conversation id may take either.
OWN_WORKSPACE_SLOT_PREFIX = "own:"
# What a workspace's record carries: its tuple, its volume and bundle disk,
# ``call_id``, the call a fresh workspace was made for, and ``workspace_id``,
# the person's own workspace it is ("" for a conversation's or a skill's).
WORKSPACE_RECORD_FIELDS = ("conversation_id", "bundle_id", "skill_name", "image_stack", "volume_id",
                           "bundle_disk", "call_id", "size_class", "workspace_id")


def workspace_record_fields(options: Mapping[str, Any]) -> Dict[str, str]:
    """The registry fields of a workspace start, from its options; every backend records these."""
    return {name: str(options.get(name) or "") for name in WORKSPACE_RECORD_FIELDS}


def is_fresh_workspace(record: Any) -> bool:
    """A workspace made for one call, to be discarded after it (its record names the call)."""
    return record.role == WORKSPACE_ROLE and bool((record.fields or {}).get("call_id"))


def own_workspace_id(record: Any) -> str:
    """The person's own workspace this seat is (its record names it); "" for any other workspace."""
    return str((record.fields or {}).get("workspace_id") or "") if record.role == WORKSPACE_ROLE else ""


@dataclass(frozen=True)
class SizeClass:
    """A seat's memory and vCPUs, by name; a Firecracker golden is cut at one, a Docker seat is limited to one."""

    name: str
    mem_mib: int
    vcpus: int

    @property
    def pids_max(self) -> int:
        """The processes (threads count) a seat of this class may hold where its substrate caps them: one per MiB."""
        return self.mem_mib


# The size classes; the host agent's bake table names the same ones
# (tests/unit/seat/test_seat_roles.py holds the two equal).
# Each class's memory is the SDK's table (``motet_sdk.seat_resources.CLASS_MEMORY_MIB``), which
# ``motet bundle run`` limits a bundle process with; the vCPUs are the platform's.
_CLASS_VCPUS: Dict[str, int] = {"xsmall": 1, "small": 1, "medium": 2, "large": 2, "xlarge": 4}
SIZE_CLASSES: Dict[str, SizeClass] = {
    name: SizeClass(name, CLASS_MEMORY_MIB[name], vcpus) for name, vcpus in _CLASS_VCPUS.items()
}
# The classes the operator offers bundle seats; the host agent cuts a golden for each (the same setting).
ENV_BUNDLE_CLASSES = "MOTET_FC_BUNDLE_CLASSES"
DEFAULT_BUNDLE_CLASSES: Tuple[str, ...] = ("medium", "large")
BUNDLE_SIZE_CLASSES: Tuple[str, ...] = ("medium", "large", "xlarge")


def offered_bundle_classes() -> Tuple[str, ...]:
    """The classes this stack offers bundle seats (``MOTET_FC_BUNDLE_CLASSES``, default ``medium,large``), smallest first."""
    import os

    wanted = {c.strip() for c in (os.environ.get(ENV_BUNDLE_CLASSES) or "").split(",") if c.strip()}
    offered = tuple(c for c in BUNDLE_SIZE_CLASSES if c in wanted)
    return offered or DEFAULT_BUNDLE_CLASSES


@dataclass(frozen=True)
class WorkspaceSize:
    """What a workspace may use: its size class and its ``/scratch`` volume's bytes."""

    size_class: SizeClass
    volume_bytes: int

    def describe(self) -> str:
        """In an admin's words: "1 GiB memory, 2 vCPUs, 5 GiB disk"."""
        c = self.size_class
        memory = f"{c.mem_mib // 1024} GiB" if c.mem_mib % 1024 == 0 else f"{c.mem_mib} MiB"
        return f"{memory} memory, {c.vcpus} vCPU{'s' if c.vcpus > 1 else ''}, {self.volume_bytes >> 30} GiB disk"


# A workspace's /scratch by its size class: a Firecracker workspace golden of
# a class is cut against a volume of this size, so the class fixes both. The
# host agent's bake table names the same (tests/unit/seat/test_workspace_limits.py).
WORKSPACE_VOLUME_BYTES: Dict[str, int] = {"small": 2 << 30, "medium": 5 << 30, "large": 10 << 30}
# The conversation workspace (and a fresh one of ``core.code_shell``) runs
# builds next to a dev server; a skill's runs in ``small`` unless its bundle's
# ``config/exec.yaml`` asks for more (``x-seat.size_class``, approved at install).
CONVERSATION_WORKSPACE_CLASS = "medium"
SKILL_WORKSPACE_CLASS = "small"


def workspace_class_size(name: str) -> WorkspaceSize:
    """A workspace size class's memory, vCPUs and ``/scratch``; KeyError for a class no workspace takes."""
    return WorkspaceSize(SIZE_CLASSES[name], WORKSPACE_VOLUME_BYTES[name])


def workspace_size(options: Mapping[str, Any]) -> WorkspaceSize:
    """The size of the workspace a start names: its ``size_class``, else its kind's (a skill's or the conversation's)."""
    default = SKILL_WORKSPACE_CLASS if options.get("skill_name") else CONVERSATION_WORKSPACE_CLASS
    return workspace_class_size(str(options.get("size_class") or default))


BUNDLE = SeatRoleSpec(
    name=BUNDLE_SEAT_ROLE, prefix="bundle_", label="Bundle", shelf="bundle", component="", taskiq=True,
    on_demand=False, side=True, linked=False, release_order=10, report_key="bundles",
    start_fields=frozenset({"bundle_id", "image_ref", "namespace", "size_class"}),
    required_fields=frozenset({"bundle_id", "image_ref", "namespace"}),
    warm_version=_own_warm_version,
)
MEDIA = SeatRoleSpec(
    name=MEDIA_SEAT_ROLE, prefix="media_", label="Media", shelf="media", component=MEDIA_COMPONENT, taskiq=True,
    on_demand=True, side=True, linked=False, warm_version=_own_warm_version, release_order=20, report_key="media",
    seat_ids=_media_seat_ids, start_options=lambda domain: {"concurrency": media_seat_jobs()},
)
DEVICE_BROKER = SeatRoleSpec(
    name=DEVICE_BROKER_SEAT_ROLE, prefix="broker_", label="Device broker", shelf="device_broker", component=DEVICE_COMPONENT,
    taskiq=True, on_demand=True, side=True, linked=False, warm_version=_own_warm_version, release_order=30,
    report_key="device_broker", seat_ids=lambda tenant_id, _domain: [device_broker_seat_id(tenant_id)],
)

# A tenant's own Valkey: one per tenant, never a Taskiq worker, no lease. Its
# password rides the start to the guest only (``valkey_password``); the record
# keeps its volume, class and the address its host's gateway reaches.
# ``fresh_volume`` starts it on a blank volume that is never looked for in the
# bucket: the restart after the fence refused a copy older than its last start.
VALKEY = SeatRoleSpec(
    name=VALKEY_SEAT_ROLE, prefix="valkey_", label="Valkey", shelf="valkey", component="", taskiq=False,
    on_demand=False, side=False, linked=False,
    start_fields=frozenset({"volume_id", "size_class", "valkey_password", "fresh_volume"}),
    required_fields=frozenset({"volume_id", "valkey_password"}),
    warm_version=lambda record: snapshot_alias(record.snapshot_id).startswith("valkey-"),
    volume_state=True,
)
# What a tenant Valkey's record carries; never its password.
VALKEY_RECORD_FIELDS = ("volume_id", "size_class", "service_host", "service_port", "gateway_host", "gateway_port", "gateway_db")


def volume_for(record: Any) -> str:
    """The named volume a record's seat keeps across a stop ("" for a role whose state is not a volume).

    ``fields["volume_id"]``; a tenant Valkey's volume is named after its seat.
    """
    if record is None:
        return ""
    spec = SEAT_ROLES.get(str(getattr(record, "role", "") or ""))
    if spec is None or not spec.volume_state:
        return ""
    volume = str((getattr(record, "fields", None) or {}).get("volume_id") or "")
    return volume or (str(record.seat_id) if spec.name == VALKEY_SEAT_ROLE else "")

def mcp_server_record_fields(start: Any, disk: str = "") -> Dict[str, str]:
    """What an MCP server seat's record carries beyond its identity: the version disk it runs, and its ``warm``."""
    fields = {"warm": "false" if start.option("warm") is False else "true"}
    if disk:
        fields["bundle_disk"] = disk
    return fields


def mcp_server_keeps_memory(record: Any) -> bool:
    """Whether a release of this MCP server seat should keep its memory: its service's ``x-seat.warm`` (true when unrecorded)."""
    return str((getattr(record, "fields", None) or {}).get("warm") or "true") != "false"


# The field of an MCP server seat's record that names the lockbox entry revision its server was started with.
MCP_ENTRY_REVISION_FIELD = "entry_revision"


def mcp_server_entry_revision(record: Any) -> str:
    """The revision of the person's lockbox entry this MCP server seat's server was last started with; "" for a
    server that acts as no person, and for a seat started before the field was kept."""
    return str((getattr(record, "fields", None) or {}).get(MCP_ENTRY_REVISION_FIELD) or "")


# The field of an MCP server seat's record that says when the idle pass last compared that revision with the entry's row.
MCP_ENTRY_CHECKED_AT_FIELD = "entry_checked_at"


def mcp_server_entry_checked_at(record: Any) -> float:
    """When the idle pass last read this seat's entry row (epoch seconds); 0.0 for a seat it has not read for yet."""
    try:
        return float((getattr(record, "fields", None) or {}).get(MCP_ENTRY_CHECKED_AT_FIELD) or 0.0)
    except (TypeError, ValueError):
        return 0.0


#: Where a seat's record keeps its wrapped shelf key (a JSON string); kept across a re-start of the seat.
SHELF_KEY_FIELD = "shelf_key"
#: Where a volume role's record and inventory row keep its volume's seal generations as of their last change.
VOLUME_SEAL_FIELD = "volume_seal"


def keeps_volume(record: Any) -> bool:
    """Whether a stop keeps this seat's named volume (``stopped``): a role whose state is a volume, not a one-call workspace."""
    return record is not None and bool(volume_for(record)) and not is_fresh_workspace(record)


SEAT_ROLES: Dict[str, SeatRoleSpec] = {
    spec.name: spec for spec in (WORKER, MCP_SERVER, WORKSPACE, BUNDLE, MEDIA, DEVICE_BROKER, VALKEY)
}
ROLE_NAMES: Tuple[str, ...] = tuple(SEAT_ROLES)
# The roles started per tenant on demand for one component (media, the device broker).
ON_DEMAND_ROLES: Dict[str, SeatRoleSpec] = {name: spec for name, spec in SEAT_ROLES.items() if spec.on_demand}
# Seats that are Taskiq workers, whose record decides the tenant they serve.
TASKIQ_SEAT_ROLES: FrozenSet[str] = frozenset(name for name, spec in SEAT_ROLES.items() if spec.taskiq)
# A tenant's side seats: each with its own warm snapshot, beside its Core seats.
SIDE_SEAT_ROLES: FrozenSet[str] = frozenset(name for name, spec in SEAT_ROLES.items() if spec.side)
# The side roles in the order a tenant's release takes them (``release_order``).
SIDE_RELEASE_ROLES: Tuple[SeatRoleSpec, ...] = tuple(
    sorted((spec for spec in SEAT_ROLES.values() if spec.side), key=lambda spec: spec.release_order))
# Roles whose seats are reached by an owner seat over a link.
LINKED_ROLES: FrozenSet[str] = frozenset(name for name, spec in SEAT_ROLES.items() if spec.linked)
# What Manage shows for each role.
ROLE_LABELS: Dict[str, str] = {name: spec.label for name, spec in SEAT_ROLES.items()}


def role_spec(role: str) -> SeatRoleSpec:
    """The row for ``role``; raises for a role the table does not know."""
    try:
        return SEAT_ROLES[role]
    except KeyError:
        raise ValueError(f"unknown seat role {role!r}; one of {', '.join(ROLE_NAMES)}") from None


@dataclass(frozen=True)
class SeatStart:
    """What a lifecycle backend starts: one seat of one role for one tenant, with the role's fields.

    ``blank`` (a worker only) wakes a blank for the tenant to claim instead
    of the tenant's warm version; ``by_load`` lets a fleet place that blank
    by load rather than where the tenant's version is. ``snapshot_hint``
    names the version the registry knows; a fleet sets it per host.
    ``options`` are the role's fields (``SeatRoleSpec.start_fields``);
    unknown or missing ones are refused here, before any host is asked.
    """

    role: str
    seat_id: str
    tenant_id: str = ""
    blank: bool = False
    concurrency: int = 0
    cpu_weight: int = 0
    snapshot_hint: str = ""
    by_load: bool = False
    # Out of the repr: a tenant Valkey's start carries its password here.
    options: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        spec = role_spec(self.role)
        if not (self.seat_id or "").strip():
            raise ValueError(f"a {spec.noun} start needs a seat id")
        if self.blank and self.role != WORKER_ROLE:
            raise ValueError(f"only a worker seat starts from the blank shelf, not a {spec.noun}")
        unknown = sorted(set(self.options) - spec.start_fields)
        if unknown:
            raise ValueError(f"a {spec.noun} start takes no {', '.join(unknown)}")
        missing = sorted(name for name in spec.required_fields if not self.options.get(name))
        if missing:
            raise ValueError(f"a {spec.noun} start needs {', '.join(missing)}")
        object.__setattr__(self, "options", dict(self.options))

    @property
    def spec(self) -> SeatRoleSpec:
        return SEAT_ROLES[self.role]

    @property
    def shelf(self) -> str:
        """The host shelf this start names."""
        return "blank" if self.blank else self.spec.shelf

    def option(self, name: str, default: Any = None) -> Any:
        return self.options.get(name, default)

    def with_hint(self, snapshot_hint: str) -> "SeatStart":
        """This start with a version to restore (what a fleet gives each host it tries)."""
        return dataclasses.replace(self, snapshot_hint=snapshot_hint)


__all__ = [
    "volume_for", "MCP_ENTRY_REVISION_FIELD", "mcp_server_entry_revision",
    "MCP_ENTRY_CHECKED_AT_FIELD", "mcp_server_entry_checked_at",
    "BUNDLE", "BUNDLE_SEAT_ROLE", "DEVICE_BROKER", "DEVICE_BROKER_SEAT_ROLE", "ENV_MAX_MEDIA_SEATS", "ENV_MEDIA_SEAT_JOBS",
    "LINKED_ROLES", "MCP_SERVER", "MCP_SERVER_ROLE", "MEDIA",
    "MEDIA_SEAT_ROLE", "ON_DEMAND_ROLES", "ROLE_LABELS", "ROLE_NAMES", "SEAT_ROLES", "SIDE_RELEASE_ROLES", "SIDE_SEAT_ROLES", "SeatRoleSpec",
    "BUNDLE_RUNTIME_RESERVE_MIB", "BUNDLE_SIZE_CLASSES", "DEFAULT_BUNDLE_CLASSES", "ENV_BUNDLE_CLASSES",
    "bundle_process_memory_mib", "offered_bundle_classes",
    "SIZE_CLASSES", "SeatStart", "SizeClass", "TASKIQ_SEAT_ROLES", "VALKEY", "VALKEY_DEFAULT_CLASS",
    "VALKEY_CLASSES", "VALKEY_RECORD_FIELDS", "VALKEY_SEAT_ROLE", "VALKEY_VOLUME_BYTES", "WORKER", "WORKER_ROLE", "WORKSPACE",
    "WORKSPACE_ROLE", "WORKSPACE_VOLUME_BYTES", "WorkspaceSize", "device_broker_seat_id", "valkey_seat_id",
    "max_media_seats_per_tenant", "media_seat_ids", "media_seat_jobs", "role_spec", "snapshot_alias",
    "snapshot_version_stamp", "warm_snapshot_alias", "workspace_class_size", "workspace_size",
]
