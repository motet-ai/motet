"""
Motet - Docker seat backend

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    The seat lifecycle backend for a host whose platform container shares a
    Docker daemon with the seats (local Compose, and EC2 without
    Firecracker). Resolves a seat id to its container by Compose label,
    mints tenant seats with ``docker run`` from a per-role reference
    container, and writes the same seat registry as the Firecracker
    backend through ``SeatRegistryHooks``. Selected by
    ``get_lifecycle_backend`` in ``backends`` when
    ``MOTET_LIFECYCLE_BACKEND`` is ``docker`` (the default).

Dependencies:
    - subprocess: the Docker CLI
    - motet.core.utils.async_helpers: run_blocking_io offloads CLI waits so a
      command portal does not stall the Taskiq loop
    - motet.core.workers.worker_utils: extract_hostname_from_worker_id
    - motet.core.distributed.seats.docker_seat_runtime: the seat runtime
      volume an MCP server seat mounts into its server's image

Usage:
    from motet.core.distributed.seats.backends_docker import DockerSeatBackend

    backend = DockerSeatBackend()
    backend.start_seat(SeatStart(role="worker", seat_id="core_ab12cd34", tenant_id="acme"))  # a minted seat
    backend.stop_seat("core_ab12cd34", tenant_id="acme")   # a worker: ``outcome: discarded``

Notes:
    - Docker CLI (start/stop/restart, inspect, ps) always goes through
      run_blocking_io. core.worker_lifecycle is a portal-side command.
    - Capabilities: ``HOST_OBSERVATION`` only. There is no shelf: a
      container is running or it is not, so ``hibernate_seat`` raises
      ``SeatBackendUnsupported``, ``tenant_snapshot_id`` answers None and
      ``forget_snapshot`` answers ``note: no_shelf``. ``stop_seat`` stops a
      workspace's or tenant Valkey's container and keeps it with its named
      volume (``outcome: stopped``, the record naming it in
      ``fields["container"]``; a start under the seat's id picks it back
      up), and removes any other seat's container (``discarded``): a leased
      role's container holds a lease the stop revoked, so its next start
      would mint it again anyway. A stop of a seat with no record (a
      Compose worker) ``docker stop``s its container and answers
      ``discarded`` with ``note: compose_service``: the container stays
      Compose's. Every stop or discard stops the running seats the seat
      owned. Seat logs, bundle disk builds,
      snapshot pushes and a fleet are a Firecracker host's.
    - ``start_seat`` of a worker from the blank shelf starts a Compose
      worker's container; every other start mints a seat by cloning its
      role's reference container.
    - A minted Taskiq seat carries ``MOTET_SEAT_LIFECYCLE_BACKEND=docker``,
      so its own readiness row is stamped as a minted seat's. A row whose
      container is not running (stopped or removed) is then a ghost:
      ``ensure_tenant_seat``, routing and the registry reconcile skip or
      remove it.
    - ``discard_seat`` removes a seat's container (its pair and run volume
      with it) and its named volume, if it has one.
    - A workspace container is labelled with the digest of the link files
      it was given (``motet.seat.link_digest``) and re-minted, running or
      stopped, when this side's differ, so a changed link reaches it; its
      volume stays.
    - A workspace container is limited to its kind's size
      (``roles.workspace_size``): the class's memory with no swap past it,
      its vCPUs, and as many processes as the class has MiB; labelled
      ``motet.seat.size`` and re-minted at another size. Its volume takes a
      quota of the kind's volume size where the local driver enforces one
      (asked once with a probe volume); otherwise the container gets
      ``MOTET_WORKSPACE_SCRATCH_LIMIT_BYTES`` and its link server checks
      ``/scratch`` against it.
    - A skill workspace whose policy is ``none`` or some hosts (the start's
      ``network``) is gated: the container on ``--network none`` and its
      gate (``<container>-gate``, ``motet.core.seat.workspace_gate``) on
      the workspaces bridge, sharing ``motet-seat-<seat>-run`` at
      ``NET_DIR``. The gate relays the link to the container's socket and
      runs the egress proxy with the policy; the answer's link is the
      gate's. The gate alone holds the link's secret: it speaks the link's
      proof (TLS keyed on the secret) on the bridge and takes a request's
      credentialed upstreams off the header for its proxy, and the
      container, which only the gate reaches over the socket, is given
      none. Labelled ``motet.seat.network`` and re-minted for another
      policy; the pair stops, wakes, re-mints and goes as one
      (``_paired_container``). A conversation workspace whose person lets
      its code use a Lockbox entry (the start's ``network`` is ``open``
      and ``proxied``) is gated the same way, labelled ``proxied``: its
      gate's proxy admits any public host and adds the person's
      credentials, which it takes off the header as it does a skill's.
    - ``running_link`` answers a running workspace container's link as its
      start does (the container, or its gate when gated, on the workspaces
      bridge, ``SEAT_LINK_PORT`` and the secret from the listener's
      environment), and None for a stopped container or gate, which it
      never starts. Every link names ``proof: "tls-psk"``.
    - A bundle seat is the worker's container settings with the bundle's
      pinned image (labelled ``motet.seat.image_ref``, re-minted when the
      pin changes), ``MOTET_WORKER_BUNDLE_ID``, and no Docker socket. Its
      bundle container takes the seat's size class (the start's
      ``size_class``, ``medium`` when it names none): the bundle process's
      memory is the class less the runtime's reserve, as on a Firecracker
      seat, with the class's CPUs. The pair is labelled ``motet.seat.size``
      and re-minted at another class; its record carries the class and
      the class's memory.
    - An MCP server seat is not a clone: a container of the server's pinned
      image (a remote version's: the seat runtime image,
      ``MCP_SEAT_RUNTIME_SERVICES``) on the network the Valkey gateway is
      on, with the seat runtime image's runtime
      mounted read-only from its volume (``docker_seat_runtime``) and
      started through its loader, the checkout's ``SEAT_APP_MEMBERS``
      bound read-only one by one (never its root or a dotfile), booted from
      ``MOTET_SEAT_WAKE`` with a link secret minted per start, hardened
      (``MCP_SERVER_CAPS`` only, no new privileges, a read-only root with a
      tmpfs ``/tmp``, the size class's limits, no restart, no socket). It
      serves its own stream link under a lease the gateway alone accepts.
      Every start is cold; a release discards it.
    - A seat's env is its template's less the template's identity and every
      secret a Firecracker seat's wake never carries: model provider keys
      (both spellings), database and Keycloak credentials, the host agent
      token, ``HF_TOKEN``, the Google OAuth client secret, and for a bundle
      seat the GitHub tokens too (``_seat_secret_drop``); in lease mode
      also the vault master key.
    - A seat's env carries its tenant's user grant mode and, with grants
      on, the grant public keys (``_grant_env``), never the template's. A
      stopped seat whose mode or keys differ from today's is minted again.
    - Seat ids, and so seat container and volume names, are the same in
      every stack on one Docker daemon. Every seat container and volume
      carries ``motet.seat.stack`` (the Compose project); a backend lists,
      stops, re-mints and removes only its own stack's and ones minted
      without the label, and refuses a tenant Valkey whose name or volume
      another stack holds. Every container and volume removal goes through
      ``_remove_containers`` / ``_remove_volume``, which refuse another
      stack's (``_removal_refusal``).
    - Compose-service lookups (seat templates, a Compose worker's container)
      stay inside one Compose project: ``MOTET_LIFECYCLE_DOCKER_COMPOSE_PROJECT``,
      else the platform container's own project label, kept once read. A
      read that finds no project is retried on the next call and logged
      once; until one is found the backend lists every stack's seats as
      its own but removes no container or volume labelled with a stack. A
      running template wins over a stopped one.
    - With ``MOTET_SEAT_LOGS_DIR`` set (Compose: ``/app/.motet/seat-logs``),
      every tenant and bundle seat gets its own inbox of the
      local seat log store mounted at ``/run/motet/seat-log``
      (``MOTET_TENANT_LOG_DIR``), and the store's ``meta.json`` names its
      tenant and role (``motet.core.observability.seat_logs_local``).
"""

from __future__ import annotations

import json
import os
import time
import re
import subprocess
from typing import Any, Dict, List, Mapping, Optional, Tuple

import structlog

from motet.core.distributed.seats.backends import (
    OUTCOME_BUSY,
    OUTCOME_DISCARDED,
    OUTCOME_STOPPED,
    VAULT_MODES,
    Capability,
    unsupported,
)
from motet.core.distributed.seats.registry_hooks import SeatRegistryHooks
from motet.core.distributed.seats.roles import (
    BUNDLE_SEAT_ROLE,
    DEVICE_BROKER_SEAT_ROLE,
    mcp_server_record_fields,
    MCP_SERVER,
    MEDIA_SEAT_ROLE,
    SIZE_CLASSES,
    TASKIQ_SEAT_ROLES,
    VALKEY,
    WORKER_ROLE,
    WORKSPACE,
    WORKSPACE_ROLE,
    SeatStart,
    SizeClass,
    WorkspaceSize,
    is_fresh_workspace,
    keeps_volume,
    volume_for,
    workspace_record_fields,
    workspace_size,
)
from motet.core.seat.link import LINK_PROOF, SEAT_LINK_PORT
from motet.core.seat.workspace_server import GATED_ENV, NET_DIR, NETWORK_ENV, SCRATCH_LIMIT_ENV
from motet.core.utils.async_helpers import run_blocking_io
from motet.core.utils.env import env_int
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)


def _run_docker_cli(
    args: List[str],
    *,
    timeout: int,
    input: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    """Run a Docker CLI command without stalling a command portal; ``input`` is its stdin."""
    return run_blocking_io(
        subprocess.run,
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        input=input,
    )


def _cli_error(result: subprocess.CompletedProcess, what: str) -> str:
    """What a failed Docker CLI call said (its stderr, else its stdout), else ``<what> failed``."""
    return (result.stderr or result.stdout or "").strip() or f"{what} failed"


SEAT_LABEL_ID = "motet.seat.id"
SEAT_LABEL_ROLE = "motet.seat.role"
SEAT_LABEL_TENANT = "motet.seat.tenant"

# Per-role reference container. Env wins; otherwise the local Compose
# stack's stopped seat template (profile seat-templates).
SEAT_TEMPLATE_ENV = "MOTET_LIFECYCLE_DOCKER_TEMPLATE_{role}"
SEAT_TEMPLATE_SERVICES = {
    WORKER_ROLE: ("worker-1",),
    MEDIA_SEAT_ROLE: ("media-1",),
}
# The seat runtime an MCP server seat starts with (and a remote server's bridge runs in) comes
# from this Compose service's image; the env var names a container of it instead.
MCP_SEAT_RUNTIME_SERVICES = ("seat-runtime",)
MCP_SEAT_RUNTIME_TEMPLATE_ENV = "MOTET_LIFECYCLE_DOCKER_TEMPLATE_SEAT_RUNTIME"
# A bundle seat is a pair: the runtime container clones the worker's (network,
# binds, command, image), and the bundle container runs the bundle's pinned
# image with the bundle process, sharing the session socket and the code.
_TEMPLATE_ROLE = {BUNDLE_SEAT_ROLE: WORKER_ROLE, DEVICE_BROKER_SEAT_ROLE: WORKER_ROLE}
# Binds a bundle seat's runtime container never inherits: it starts the least
# vetted code in the system and gets no handle on the Docker daemon.
_BUNDLE_SEAT_BIND_DROP = frozenset({"/var/run/docker.sock"})
# The bundle container of a pair: its label role, its name suffix, its mounts.
BUNDLE_PROCESS_ROLE = "bundle_process"
BUNDLE_CONTAINER_SUFFIX = "-bundle"
BUNDLE_SOCKET_DIR = "/run/motet/bundle"
BUNDLE_CODE_DIR = "/bundle"
BUNDLE_PROCESS_USER = "65534:65534"
BUNDLE_OUTPUT_FILE_NAME = "bundle-output.log"  # motet_sdk.process.init.OUTPUT_FILE_NAME

# The minted-seat stamp a seat's own registration reads (``worker_readiness``).
SEAT_LIFECYCLE_BACKEND_ENV = "MOTET_SEAT_LIFECYCLE_BACKEND"
DOCKER_LIFECYCLE_BACKEND = "docker"

# Env a seat must not inherit verbatim from its reference.
GRANT_MODE_ENV = "MOTET_USER_GRANT_MODE"
GRANT_JWKS_ENV = "MOTET_USER_GRANT_JWKS"


def _grant_env(tenant_id: str) -> List[str]:
    """The user grant settings a seat for ``tenant_id`` starts with: its tenant's mode and, when grants are on, the public keys.

    A Docker seat reads both from its environment, as a Firecracker guest
    does after its wake payload sets them. The JWKS is written with sorted
    keys so a stopped seat's value compares equal while the keys are the same.
    """
    from motet.core.security.user_grant_dispatch import seat_grant_settings

    mode, jwks = seat_grant_settings(tenant_id)
    out = [f"{GRANT_MODE_ENV}={mode}"]
    if jwks is not None:
        out.append(f"{GRANT_JWKS_ENV}={json.dumps(jwks, sort_keys=True, separators=(',', ':'))}")
    return out


_SEAT_ENV_DROP = frozenset({
    "MOTET_WORKER_ID",
    SEAT_LIFECYCLE_BACKEND_ENV,
    "MOTET_WORKER_ASSIGNED_TENANT_ID",
    "MOTET_WORKER_BLANK_POOL",
    "MOTET_WORKER_CONCURRENCY",
    "MOTET_TENANT_ID",
    # A seat reaches its tenant's Valkey through its gateway, never directly, and never opens the map.
    "MOTET_TENANT_VALKEY_TEST_INSTANCE",
    "MOTET_TENANT_VALKEY_SEAL_KEY",
    # A seat's user grant mode is its tenant's and its keys are today's, set at its start.
    GRANT_MODE_ENV,
    GRANT_JWKS_ENV,
})
# Also left out of a seat that holds a vault lease: the platform's vault key.
_LEASE_MODE_DROP = frozenset({
    "MOTET_VAULT_MASTER_KEY",
    "MOTET_ALLOW_EPHEMERAL_MASTER_KEY",
    "MOTET_VAULT_AUTH_TOKEN",
    "MOTET_VAULT_RESOLVE_URL",
})
DEFAULT_VAULT_RESOLVE_URL = "http://motet-api:8000/api/v1/vault/resolve"
# Never in any Docker seat, in either vault mode: what a Firecracker seat's
# wake never carries. Database and Keycloak credentials, the host agent
# token, Hugging Face and Google OAuth client secrets. Model provider keys
# are added from the provider list (``_seat_secret_drop``).
_SEAT_SECRET_DROP = frozenset({
    "POSTGRES_URL",
    "MOTET_POSTGRES_URL",
    "MOTET_AUDIT_DATABASE_URL",
    "MOTET_AUDIT_INGEST_DATABASE_URL",
    "MOTET_AUDIT_READ_DATABASE_URL",
    "MOTET_AUDIT_INGEST_DB_PASSWORD",
    "MOTET_AUDIT_API_DB_PASSWORD",
    "MOTET_AUDIT_RETENTION_DATABASE_URL",
    "MOTET_AUDIT_RETENTION_DB_PASSWORD",
    "MOTET_VAULT_DATABASE_URL",
    "MOTET_VAULT_DB_PASSWORD",
    "MOTET_CATALOG_DATABASE_URL",
    "MOTET_CATALOG_DB_PASSWORD",
    "KC_DB_PASSWORD",
    "KEYCLOAK_ADMIN_PASSWORD",
    "MOTET_LIFECYCLE_FC_TOKEN",
    "HF_TOKEN",
    "GOOGLE_OAUTH_CLIENT_SECRET",
})
# A bundle seat's wake carries its lease and nothing else, so its runtime
# container also loses the GitHub tokens a worker seat may hold.
_BUNDLE_SEAT_SECRET_DROP = frozenset({"GITHUB_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN", "GITHUB_PERSONAL_TOKEN"})


def _seat_secret_drop(role: str) -> frozenset:
    """Template env names no seat of ``role`` holds: secrets plus every model provider key.

    Provider keys go by both spellings: ``MOTET_{P}_API_KEY`` (the platform's
    setting) and the vendor's own ``{P}_API_KEY`` a host may export. A seat
    reads its tenant's key, or the platform's under the provider policy,
    over the vault (``resolve_provider_key``), never from its env.
    """
    from motet.core.models.provider_keys import KNOWN_PROVIDERS

    provider = {f"MOTET_{p.upper()}_API_KEY" for p in KNOWN_PROVIDERS}
    provider |= {f"{p.upper()}_API_KEY" for p in KNOWN_PROVIDERS}
    provider |= {"GOOGLE_API_KEY", "MODEL_API_KEY"}
    extra = _BUNDLE_SEAT_SECRET_DROP if role == BUNDLE_SEAT_ROLE else frozenset()
    return _SEAT_SECRET_DROP | frozenset(provider) | extra


def docker_seat_vault_mode() -> str:
    """``lease`` (default: a seat gets a tenant-scoped lease, never the master key) or ``master_key``."""
    mode = (os.getenv("MOTET_DOCKER_SEAT_VAULT_MODE") or "lease").strip().lower()
    return mode if mode in VAULT_MODES else "lease"


def docker_seat_device_relays() -> str:
    """Where Docker device broker seats dial the device relay's broker port: comma-separated ``host:port``."""
    return (os.getenv("MOTET_DOCKER_SEAT_DEVICE_RELAYS") or "device-relay:6394").strip()


def docker_seat_gateway_url() -> str:
    """Where leased Docker seats reach Valkey: the local Valkey gateway."""
    return (os.getenv("MOTET_DOCKER_SEAT_GATEWAY_URL") or "redis://claim:claim@valkey-gateway:6390/1").strip()


def docker_seat_vault_resolve_url() -> str:
    return (os.getenv("MOTET_DOCKER_SEAT_VAULT_RESOLVE_URL") or DEFAULT_VAULT_RESOLVE_URL).strip()

# Container paths whose host side must be per-seat rather than shared. Compose
# already gives worker-1 and worker-2 separate Playwright caches "to avoid
# concurrent install races on a shared volume"; a minted seat inherits that
# hazard unless its own are rewritten.
_PER_SEAT_MOUNTS = ("/tmp/playwright-browsers", "/tmp/imf_bundles")

# Workspace seats: a container from the bundle exec
# image on its own bridge, a named volume at /scratch, the workspace link
# as its process.
WORKSPACE_NETWORK_ENV = "MOTET_LIFECYCLE_DOCKER_WORKSPACE_NETWORK"
WORKSPACE_NETWORK_DEFAULT = "motet_workspaces"
WORKSPACE_LINK_DIR = "/motet"
WORKSPACE_READY_TIMEOUT_S = 30.0
# MCP server seats: a container of the server's own pinned image, with the seat
# runtime mounted into it (``docker_seat_runtime``) and booted from a one-shot wake.
MCP_SERVER_DEFAULT_CLASS = "small"
MCP_SERVER_READY_TIMEOUT_S = 60.0
MCP_SERVER_SERVING_MARKER = "MCP_SERVER_SERVING"
SEAT_WAKE_ENV = "MOTET_SEAT_WAKE"  # motet.core.seat.entry.WAKE_ENV
# The root runtime switches to the child's uid (SETUID, SETGID), signals it
# (KILL) and enters the image's working directory before the switch
# (DAC_OVERRIDE); nothing else.
MCP_SERVER_CAPS = ("SETUID", "SETGID", "KILL", "DAC_OVERRIDE")
MCP_SERVER_TMPFS = "/tmp:rw,nosuid,nodev,size=256m"
# What of a checkout mounted at ``/app`` an MCP server seat gets, read-only,
# one path each: never the checkout's root, never a dotfile (``.env``).
SEAT_APP_MEMBERS = ("motet", "motet-sdk/src", "config", "pyproject.toml")
SEAT_LABEL_VOLUME = "motet.seat.volume"
SEAT_LABEL_IMAGE_REF = "motet.seat.image_ref"
# The digest of the link files a workspace container was given: one whose
# files differ from this side's (a deploy changed the link) is re-minted.
SEAT_LABEL_LINK_DIGEST = "motet.seat.link_digest"
# The size a workspace container was minted at (``_workspace_size_label``):
# one minted at another is re-minted, its volume kept.
SEAT_LABEL_SIZE = "motet.seat.size"
# A skill workspace whose install allows ``none`` or some hosts runs on
# ``--network none`` with a gate container beside it (``-gate``) on the
# bridge: the gate relays the link to the workspace's socket and runs the
# egress proxy with the policy (``motet.core.seat.workspace_gate``). The
# label names the policy it was minted with; another policy re-mints it.
SEAT_LABEL_NETWORK = "motet.seat.network"
SEAT_LABEL_GATE = "motet.seat.gate"
# A tenant Valkey container: a digest of the password it was minted with (a new password re-mints it).
SEAT_LABEL_SECRET_DIGEST = "motet.seat.secret_digest"
# The stack (Compose project) a seat container or volume belongs to (``_stack_labels``). Seat ids, and so
# container and volume names, are the same in every stack on one Docker daemon (``valkey_seat_id`` hashes the
# tenant id only): a stack finds, stops, re-mints and removes only its own seats and seats minted without it.
SEAT_LABEL_STACK = "motet.seat.stack"
# A tenant Valkey on Docker seats: the pinned valkey-bundle (Compose's MOTET_VALKEY_IMAGE), the
# network the platform's services and the gateway reach it on, and where the gateway's hand-off is.
VALKEY_IMAGE_ENV = "MOTET_VALKEY_IMAGE"
VALKEY_NETWORK_ENV = "MOTET_LIFECYCLE_DOCKER_VALKEY_NETWORK"
VALKEY_NETWORK_DEFAULT = "motet_dev_network"
VALKEY_HANDOFF_DIR_ENV = "MOTET_TENANT_VALKEY_HANDOFF_DIR"
VALKEY_HANDOFF_DIR_DEFAULT = "/run/motet-tenant-valkeys"
# The gateway's control socket in a volume the platform shares with it: set, a stopped tenant Valkey sleeps
# behind its gateway (quiesced first, its hand-off asleep) instead of leaving it.
VALKEY_CONTROL_SOCKET_ENV = "MOTET_LIFECYCLE_DOCKER_VALKEY_CONTROL_SOCKET"
# The gateway the platform's processes reach the tenant Valkeys through (``redis://<host>:<port>/<db>``, local
# Compose: the ``valkey-gateway`` service). Set, a tenant Valkey's start answers it as ``service.gateway`` and the
# map's fleet URL goes there; empty, the platform reaches each container directly (and none may sleep).
VALKEY_GATEWAY_URL_ENV = "MOTET_LIFECYCLE_DOCKER_VALKEY_GATEWAY_URL"
# How long a minted or woken tenant Valkey may take to answer with its AOF loaded.
VALKEY_READY_TIMEOUT_S = 120.0
WORKSPACE_GATE_SUFFIX = "-gate"
WORKSPACE_GATE_LIMITS = ["--memory", "64m", "--memory-swap", "64m", "--cpus", "0.25", "--pids-limit", "64"]
# What the local volume driver answers a size it cannot enforce.
NO_VOLUME_QUOTA = "no quota support"
# Compose labels the images carry from whichever service last built them. A seat is not
# Compose-managed: blanked, they leave ``motet.seat.*`` its only identity, so no service-label lookup (worker-2's)
# resolves a seat and ``compose down --remove-orphans`` does not count it in scope.
_BLANKED_COMPOSE_LABELS = (
    "com.docker.compose.project",
    "com.docker.compose.service",
    "com.docker.compose.version",
    "com.docker.compose.oneoff",
    "com.docker.compose.config-hash",
)


def _label_args(labels: Mapping[str, str]) -> List[str]:
    """``--label key=value`` arguments, one pair per label."""
    return [arg for key, value in labels.items() for arg in ("--label", f"{key}={value}")]


def _seat_label_args(seat_id: str, role: str, tenant: str, extra: Optional[Mapping[str, str]] = None) -> List[str]:
    """The labels a seat container is found again by: its id, role and tenant, ``extra``, and its stack.

    A minted seat has no Compose service, so these labels are its only handle.
    """
    labels = {SEAT_LABEL_ID: seat_id, SEAT_LABEL_ROLE: role, SEAT_LABEL_TENANT: tenant, **(extra or {})}
    return [*_label_args(labels), *_stack_labels()]


def _blank_compose_label_args() -> List[str]:
    """``--label`` arguments that blank the image's Compose labels (``_BLANKED_COMPOSE_LABELS``)."""
    return _label_args({label: "" for label in _BLANKED_COMPOSE_LABELS})


def _extra_host_args(host_config: Mapping[str, Any]) -> List[str]:
    """``--add-host`` arguments for a template's ``ExtraHosts``."""
    return [arg for entry in host_config.get("ExtraHosts") or [] for arg in ("--add-host", str(entry))]


def _size_limits(size_class: SizeClass) -> List[str]:
    """A seat container's memory (no swap past it), CPU and process limits, from its size class."""
    return ["--memory", f"{size_class.mem_mib}m", "--memory-swap", f"{size_class.mem_mib}m",
            "--cpus", str(size_class.vcpus), "--pids-limit", str(size_class.pids_max)]


def _valkey_handoff_dir() -> str:
    return (os.environ.get(VALKEY_HANDOFF_DIR_ENV) or VALKEY_HANDOFF_DIR_DEFAULT).strip() or VALKEY_HANDOFF_DIR_DEFAULT


def _valkey_control_socket() -> str:
    return (os.environ.get(VALKEY_CONTROL_SOCKET_ENV) or "").strip()


def _valkey_gateway() -> Optional[Dict[str, Any]]:
    """``{host, port, db}`` of the gateway the platform reaches tenant Valkeys through, or None."""
    from urllib.parse import urlsplit

    raw = (os.environ.get(VALKEY_GATEWAY_URL_ENV) or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    db = (parts.path or "").lstrip("/")
    if not parts.hostname:
        raise ValueError(f"{VALKEY_GATEWAY_URL_ENV} must be redis://<host>:<port>/<db>, got {raw!r}")
    return {"host": parts.hostname, "port": parts.port or 6390, "db": int(db) if db.isdigit() else 0}


def _wait_valkey_ready(host: str, password: str, *, timeout_s: float = VALKEY_READY_TIMEOUT_S) -> str:
    """Until the Valkey at ``host`` answers with its AOF loaded; "" when it does, else why not."""
    import redis

    from motet.core.workers.concurrency_primitives import worker_sleep

    deadline = time.monotonic() + timeout_s
    last = "no answer"
    while time.monotonic() < deadline:
        client = redis.Redis(host=host, port=6379, password=password, socket_timeout=2.0, socket_connect_timeout=2.0)
        try:
            if int((client.info("persistence") or {}).get("loading", 1)) == 0:
                return ""
            last = "loading its AOF"
        except redis.RedisError as exc:
            last = f"{type(exc).__name__}: {exc}"
        finally:
            client.close()
        worker_sleep(0.2)
    return last


def workspace_network() -> str:
    return (os.environ.get(WORKSPACE_NETWORK_ENV) or WORKSPACE_NETWORK_DEFAULT).strip() or WORKSPACE_NETWORK_DEFAULT


# What each file is called in the container: the link server, the link
# layer, the command runner, the managed processes' parts, the relay
# frames a preview dials with, and a gated workspace's forwarder and its
# gate's parts (the gate, the egress proxy with its intercept path and the
# entry rules that path reads, its host rule and the tenant's seat log), and
# what gives a call its delivered secrets, sit flat beside each other there
# (the image has no motet package).
_CONTAINER_FILE_NAMES = {"workspace_server.py": "_workspace_server.py", "link.py": "_seat_link.py",
                         "runner.py": "_process_runner.py", "managed.py": "_process_managed.py",
                         "relay.py": "_link_relay.py", "egress.py": "_egress_forwarder.py",
                         "workspace_gate.py": "_workspace_gate.py", "egress_proxy.py": "_egress_proxy.py",
                         "egress_intercept.py": "_egress_intercept.py", "entry_rules.py": "_entry_rules.py",
                         "device_home.py": "_device_home.py", "tenant_log.py": "_tenant_log.py",
                         "delivered.py": "_process_delivered.py"}


def _workspace_link_files() -> List[str]:
    """Every file a workspace container or its gate runs from (``_CONTAINER_FILE_NAMES``), on this side of the Docker socket."""
    import motet.core.seat.link as link_layer
    import motet.core.seat.tenant_log as tenant_log_module
    import motet.core.seat.workspace_gate as gate_module
    import motet.core.seat.workspace_server as server_module
    import motet_sdk.link.device_home as device_home_module
    import motet_sdk.link.relay as relay_module
    import motet_sdk.entry_rules as entry_rules_module
    import motet_sdk.process.egress as forwarder_module
    import motet_sdk.process.egress_intercept as intercept_module
    import motet_sdk.process.delivered as delivered_module
    import motet_sdk.process.egress_proxy as proxy_module
    import motet_sdk.process.managed as managed_module
    import motet_sdk.process.runner as runner_module

    modules = (server_module, link_layer, runner_module, managed_module, relay_module, forwarder_module, gate_module,
               proxy_module, intercept_module, entry_rules_module, device_home_module, tenant_log_module,
               delivered_module)
    return [os.path.abspath(str(module.__file__)) for module in modules]


def gated_network(options: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """A start's network policy when the workspace needs a gate; None runs on the workspaces bridge.

    A limited policy (``none`` or hosts) does, and so does an open one
    marked ``proxied``: a workspace whose proxy adds a person's
    credentials to its requests, which reaches any public host through
    the gate.
    """
    policy = options.get("network")
    if isinstance(policy, Mapping) and policy.get("mode") in ("none", "hosts"):
        return {"mode": str(policy["mode"]), "hosts": sorted(str(h) for h in policy.get("hosts") or [])}
    if isinstance(policy, Mapping) and policy.get("mode") == "open" and policy.get("proxied"):
        return {"mode": "open", "hosts": []}
    return None


def _network_label(policy: Optional[Dict[str, Any]]) -> str:
    """``open`` (the bridge), ``proxied`` (open, behind a gate), ``none``, or ``hosts:`` and a digest of the hosts."""
    import hashlib

    if policy is None:
        return "open"
    if policy["mode"] == "open":
        return "proxied"
    if policy["mode"] == "none":
        return "none"
    return "hosts:" + hashlib.sha256(json.dumps(policy["hosts"]).encode()).hexdigest()[:16]


def _seat_log_args(binds: Optional[List[str]], seat_id: str, tenant_id: str, role: str) -> List[str]:
    """Mount the seat's own inbox of the local seat log store and point its emitter there; [] when the store is off.

    The store is ``MOTET_SEAT_LOGS_DIR`` in this (the platform's) container,
    under the checkout mounted at ``/app``; the seat gets the host side of
    its own ``inbox`` only, and the backend's ``meta.json`` names its tenant.
    """
    from motet.core.observability.seat_logs_local import SEAT_MOUNT, LocalSeatLogStore, local_root

    root = local_root()
    if root is None:
        return []
    checkout = ""
    for bind in binds or []:
        parts = str(bind).split(":")
        if len(parts) >= 2 and parts[1] == "/app":
            checkout = parts[0]
    if not checkout or not (str(root) == "/app" or str(root).startswith("/app/")):
        logger.warning("docker_seat_logs_not_mounted", seat_id=seat_id, store=str(root),
                       reason="the store is not under the checkout mounted at /app")
        return []
    try:
        LocalSeatLogStore(root).prepare_seat(seat_id, tenant_id=tenant_id, role=role)
    except OSError as exc:
        logger.warning("docker_seat_logs_not_mounted", seat_id=seat_id, store=str(root), error=str(exc))
        return []
    host_inbox = f"{checkout.rstrip('/')}{str(root)[len('/app'):]}/seats/{seat_id}/inbox"
    return ["-v", f"{host_inbox}:{SEAT_MOUNT}", "-e", f"MOTET_TENANT_LOG_DIR={SEAT_MOUNT}"]


def _workspace_link_digest() -> str:
    """One digest over the link files a workspace container is given."""
    import hashlib

    digest = hashlib.sha256()
    for path in _workspace_link_files():
        with open(path, "rb") as handle:
            digest.update(handle.read())
    return digest.hexdigest()[:16]


def _place_workspace_link(container: str) -> subprocess.CompletedProcess:
    """Copy the workspace link files into a container created but not started yet.

    One directory copy of the staging folder's contents (``<dir>/.``), which
    ``docker cp`` places in ``WORKSPACE_LINK_DIR``, creating it.
    """
    import shutil
    import tempfile

    staging = tempfile.mkdtemp(prefix="motet-workspace-link-")
    try:
        for path in _workspace_link_files():
            shutil.copyfile(path, os.path.join(staging, _container_file_name(path)))
        return _run_docker_cli(["docker", "cp", f"{staging}/.", f"{container}:{WORKSPACE_LINK_DIR}"], timeout=60)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _container_file_name(path: str) -> str:
    """The name a staged file takes in the workspace container."""
    base = os.path.basename(path)
    return _CONTAINER_FILE_NAMES.get(base, base)


def _container_env(spec: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for entry in (spec.get("Config") or {}).get("Env") or []:
        key, _, value = str(entry).partition("=")
        out[key] = value
    return out


def _docker_inspect(name: str) -> Optional[Dict[str, Any]]:
    """Full inspect payload for a container, or None."""
    result = _run_docker_cli(["docker", "inspect", name], timeout=15)
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return None
    return payload[0] if payload else None


COMPOSE_PROJECT_ENV = "MOTET_LIFECYCLE_DOCKER_COMPOSE_PROJECT"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
# The project read from this process's own container; None until a read finds one.
_own_project: Optional[str] = None
# Whether "the project cannot be read" has been logged in this process.
_unknown_project_logged = False


def _compose_project() -> str:
    """The Compose project this backend's seats and templates belong to; "" when it cannot tell.

    ``MOTET_LIFECYCLE_DOCKER_COMPOSE_PROJECT`` when set, else the project
    label of the container this process runs in (its hostname is the
    container id). A project read is kept for the process's life; a read
    that finds none is not, so the next call asks again. The first one
    that finds none logs a warning.
    """
    global _own_project, _unknown_project_logged
    explicit = os.environ.get(COMPOSE_PROJECT_ENV, "").strip()
    if explicit:
        return explicit
    if _own_project:
        return _own_project
    host = os.environ.get("HOSTNAME", "").strip()
    spec = _docker_inspect(host) if host else None
    labels = ((spec or {}).get("Config") or {}).get("Labels") or {}
    project = str(labels.get(COMPOSE_PROJECT_LABEL) or "").strip()
    if project:
        _own_project = project
    elif not _unknown_project_logged:
        _unknown_project_logged = True
        logger.warning("docker_seat_compose_project_unknown", hostname=host, setting=COMPOSE_PROJECT_ENV,
                       reason="no project label on this process's container" if spec else "this process's container cannot be inspected",
                       consequence="seats of every stack are listed as this one's; none labelled with a stack is removed")
    return project


def _project_filter() -> List[str]:
    """``docker ps`` arguments that keep a Compose-service lookup to this backend's project."""
    project = _compose_project()
    return ["--filter", f"label={COMPOSE_PROJECT_LABEL}={project}"] if project else []


def _stack_labels() -> List[str]:
    """``docker run`` / ``create`` / ``volume create`` arguments that mark a seat container or volume as this stack's."""
    project = _compose_project()
    return ["--label", f"{SEAT_LABEL_STACK}={project}"] if project else []


def _stack_is_ours(stack: str, project: Optional[str] = None) -> bool:
    """Whether a seat container or volume labelled ``stack`` is this backend's (``project``: its stack, read once by a caller over many rows).

    Its own stack's, and one minted without the label; never another
    Compose project's on the same daemon. A backend that cannot tell its
    own project lists every one; it removes none labelled with a stack
    (``_removal_refusal``).
    """
    project = _compose_project() if project is None else project
    stack = (stack or "").strip()
    return not project or not stack or stack == project


def _labels_of(spec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A ``docker inspect`` answer's labels: a container's ``Config.Labels`` or a volume's ``Labels``."""
    spec = spec or {}
    return dict((spec.get("Config") or {}).get("Labels") or spec.get("Labels") or {})


def _other_stack(spec: Optional[Dict[str, Any]]) -> str:
    """The other stack a container or volume belongs to, or "" when it is this backend's (or does not exist)."""
    stack = str(_labels_of(spec).get(SEAT_LABEL_STACK) or "").strip()
    return "" if spec is None or _stack_is_ours(stack) else stack


def _removal_refusal(spec: Optional[Dict[str, Any]]) -> str:
    """Why this backend must not remove a seat container or volume (its ``docker inspect``); "" when it may.

    Another stack's is refused. A backend that cannot tell its own stack
    refuses every one labelled with a stack, since it cannot tell its own
    from another's. One minted without the label, or not there, may go.
    """
    stack = str(_labels_of(spec).get(SEAT_LABEL_STACK) or "").strip()
    if spec is None or not stack:
        return ""
    project = _compose_project()
    if not project:
        return f"it is labelled with stack {stack!r} and this backend cannot tell its own stack"
    return "" if stack == project else f"it belongs to stack {stack!r}"


def _volume_inspect(volume: str) -> Optional[Dict[str, Any]]:
    """``docker volume inspect`` of ``volume``, or None when it does not exist."""
    result = _run_docker_cli(["docker", "volume", "inspect", volume], timeout=15)
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return None
    return payload[0] if payload else None


def _remove_volume(volume: str) -> Tuple[bool, str]:
    """``docker volume rm -f`` a seat's volume; (removed, error).

    A volume ``_removal_refusal`` refuses stays with its stack and answers
    (False, ""), logged. A removal that fails is logged and answers its error.
    """
    refused = _removal_refusal(_volume_inspect(volume))
    if refused:
        logger.warning("docker_seat_volume_kept", volume=volume, reason=refused)
        return False, ""
    gone = _run_docker_cli(["docker", "volume", "rm", "-f", volume], timeout=60)
    if gone.returncode != 0:
        error = _cli_error(gone, "docker volume rm")
        logger.warning("docker_seat_volume_rm_failed", volume=volume, error=error)
        return False, error
    return True, ""


def _resolve_seat_template(role: str) -> Optional[str]:
    """Reference container for this seat role: env, then the role's Compose service in this project.

    A running container wins over a stopped one. Another Compose project's
    container on the same daemon (the test stack, another worktree's) is
    never a template; with no match in the project the role has none.
    """
    role = _TEMPLATE_ROLE.get(role, role)
    return _template_container(SEAT_TEMPLATE_ENV.format(role=role.upper()), SEAT_TEMPLATE_SERVICES.get(role, ()))


def _resolve_mcp_seat_runtime_template() -> Optional[str]:
    """The container whose image holds the seat runtime of an MCP server seat: env, then its Compose service."""
    return _template_container(MCP_SEAT_RUNTIME_TEMPLATE_ENV, MCP_SEAT_RUNTIME_SERVICES)


def _template_container(env_name: str, services: Tuple[str, ...]) -> Optional[str]:
    """The container ``env_name`` names, else one of ``services`` in this Compose project (a running one first)."""
    explicit = os.environ.get(env_name, "").strip()
    if explicit:
        return explicit
    for service in services:
        result = _run_docker_cli(
            [
                "docker", "ps", "-a",
                "--filter", f"label=com.docker.compose.service={service}",
                *_project_filter(),
                "--format", "{{.Names}}\t{{.State}}",
            ],
            timeout=10,
        )
        if result.returncode == 0:
            rows = [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
            running = [row[0].strip() for row in rows if len(row) > 1 and row[1].strip() == "running"]
            names = running or [row[0].strip() for row in rows]
            if names:
                return names[0]
    return None


_GATEWAY_URL_VARS = ("MOTET_REDIS_URL", "MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL")


def _gateway_identity(entry: str, seat_id: str, lease: str = "") -> str:
    """A Redis URL through the Valkey gateway carries the seat's own identity, not the template worker's.

    With a vault lease the seat authenticates as itself (``seat_id:lease``);
    without one it identifies by worker id (password ``claim``), which the
    gateway accepts only in log/off mode.
    """
    name, _, value = entry.partition("=")
    if name not in _GATEWAY_URL_VARS or "@" not in value or "://" not in value:
        return entry
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(value)
    if parts.password != "claim":
        return entry
    from ...workers.worker_utils import role_prefixed

    worker_id = role_prefixed(seat_id)
    host = parts.hostname or ""
    user, secret = (seat_id, lease) if lease else (worker_id, "claim")
    netloc = f"{user}:{secret}@{host}" + (f":{parts.port}" if parts.port else "")
    return f"{name}={urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))}"


def _seat_env(
    template_env: List[str],
    *,
    seat_id: str,
    tenant_id: str,
    role: str,
    concurrency: int,
    lease: str = "",
    vault_resolve_url: str = "",
    bundle_id: str = "",
    grant_env: Optional[List[str]] = None,
) -> List[str]:
    """Reference env with the seat's own identity substituted in.

    ``grant_env`` (``_grant_env``) is the seat's user grant mode and keys;
    the template's own are never copied.

    A worker seat comes up **already assigned**, mirroring a Firecracker
    tenant-snapshot restore: it advertises its tenant on first registration
    and needs no second claim or bundle reload.

    With a vault ``lease`` (lease mode) the template's vault master key is
    left out: the seat reads the vault through ``vault_resolve_url`` with
    its lease, and reaches Valkey through the gateway as itself. In either
    mode the template's model provider keys, database credentials and the
    other secrets of ``_seat_secret_drop`` are left out.
    """
    drop = _SEAT_ENV_DROP | _seat_secret_drop(role) | (_LEASE_MODE_DROP if lease else frozenset())
    if lease:
        # Every leased seat reaches Valkey through the gateway as itself,
        # whatever its template used.
        drop = drop | frozenset(_GATEWAY_URL_VARS)
    out = [_gateway_identity(e, seat_id, lease) for e in (template_env or []) if e.split("=", 1)[0] not in drop]
    if lease:
        gateway = _gateway_identity(f"MOTET_REDIS_URL={docker_seat_gateway_url()}", seat_id, lease)
        url = gateway.split("=", 1)[1]
        out += [f"{name}={url}" for name in _GATEWAY_URL_VARS]
        out.append(f"MOTET_VAULT_AUTH_TOKEN={lease}")
        out.append(f"MOTET_VAULT_RESOLVE_URL={vault_resolve_url}")
        out.append("MOTET_VAULT_ENABLED=true")
    out.append(f"MOTET_WORKER_ID={seat_id}")
    if role in TASKIQ_SEAT_ROLES:
        out.append(f"MOTET_WORKER_ASSIGNED_TENANT_ID={tenant_id}")
        # The seat's own registration carries the minted-seat stamp, as a
        # Firecracker guest's does from its wake payload. The platform's
        # stamp can land on another scope's row than the one the seat
        # registers, and an unstamped row is never judged a ghost.
        out.append(f"{SEAT_LIFECYCLE_BACKEND_ENV}={DOCKER_LIFECYCLE_BACKEND}")
        if bundle_id:
            out.append(f"MOTET_WORKER_BUNDLE_ID={bundle_id}")
        if role in (MEDIA_SEAT_ROLE, DEVICE_BROKER_SEAT_ROLE):
            from motet.core.workers.components import ENV_WORKER_KIND, KIND_DEVICE_BROKER, KIND_MEDIA

            out.append(f"{ENV_WORKER_KIND}={KIND_MEDIA if role == MEDIA_SEAT_ROLE else KIND_DEVICE_BROKER}")
        if role == DEVICE_BROKER_SEAT_ROLE:
            from motet.core.devices.broker import ENV_DEVICE_RELAYS

            out.append(f"{ENV_DEVICE_RELAYS}={docker_seat_device_relays()}")
    if concurrency > 0:
        out.append(f"MOTET_WORKER_CONCURRENCY={concurrency}")
    out += list(grant_env or [])
    return out


def _seat_binds(binds: Optional[List[str]], seat_id: str, *, drop: frozenset = frozenset()) -> List[str]:
    """Reference binds with per-seat paths redirected away from shared ones, less ``drop`` destinations."""
    out: List[str] = []
    for bind in binds or []:
        parts = bind.split(":")
        if len(parts) < 2:
            out.append(bind)
            continue
        source, dest = parts[0], parts[1]
        rest = parts[2:]
        if dest in drop:
            continue
        if dest in _PER_SEAT_MOUNTS:
            source = (
                f"{source.rstrip('/')}/{seat_id}" if "/" in source else f"{source}_{seat_id}"
            )
        out.append(":".join([source, dest] + rest))
    return out


def _seat_cmd(cmd: Optional[List[str]], concurrency: int) -> Optional[List[str]]:
    """Reference command with --max-async-tasks retargeted at the seat's slots.

    Compose bakes the flag into the worker command and that flag is the real
    in-flight ceiling; ``MOTET_WORKER_CONCURRENCY`` alone would only change
    what the seat advertises.
    """
    if not cmd or concurrency <= 0:
        return cmd
    return [
        re.sub(r"--max-async-tasks\s+\d+", f"--max-async-tasks {concurrency}", part)
        for part in cmd
    ]



# The class a bundle seat runs in when its start names none (an install's default for a tools package).
BUNDLE_DEFAULT_CLASS = "medium"


def _bundle_size(size_class: str) -> SizeClass:
    """The size class a bundle seat runs in: ``size_class`` when bundles run in it, else ``medium``."""
    from motet.core.distributed.seats.roles import BUNDLE_SIZE_CLASSES

    return SIZE_CLASSES[size_class if size_class in BUNDLE_SIZE_CLASSES else BUNDLE_DEFAULT_CLASS]


def _bundle_container_limits(size: SizeClass) -> List[str]:
    """The bundle container's limits on a seat of ``size``: the bundle process's memory (the class's less the
    runtime's reserve, as on a Firecracker seat), the class's CPUs and the process limit."""
    from motet.core.bundles.process.launcher import DEFAULT_PIDS_MAX, ENV_PIDS_MAX
    from motet.core.distributed.seats.roles import bundle_process_memory_mib

    memory_mib = bundle_process_memory_mib(size.name)
    limits = ["--memory", f"{memory_mib}m", "--memory-swap", f"{memory_mib}m", "--cpus", str(size.vcpus)]
    pids_max = env_int(ENV_PIDS_MAX, DEFAULT_PIDS_MAX)
    if pids_max > 0:
        limits += ["--pids-limit", str(pids_max)]
    return limits


def _workspace_limits(size: WorkspaceSize) -> List[str]:
    """A workspace container's limits: its size class's (``_size_limits``)."""
    return _size_limits(size.size_class)


def _workspace_size_label(size: WorkspaceSize) -> str:
    return f"{size.size_class.name}:{size.volume_bytes}"


def checkout_app_mounts(binds: Optional[List[str]], target: str) -> List[str]:
    """``--mount`` arguments for the parts of a checkout bound at ``/app`` that the seat runtime imports.

    One read-only bind per ``SEAT_APP_MEMBERS`` path at ``target/<path>``:
    a server image's code (uid 10001 included) can read what is mounted, so
    the checkout's root and its dotfiles never are. A bind whose source is
    missing fails the start (``--mount`` creates nothing). [] when no
    ``/app`` bind: the runtime's own copy of the app is used.
    """
    source = DockerSeatBackend._bind_source(list(binds or []), "/app").rstrip("/")
    if not source:
        return []
    mounts: List[str] = []
    for member in SEAT_APP_MEMBERS:
        if not member or member.startswith(".") or "/." in f"/{member}":
            raise ValueError(f"an MCP server seat never mounts a dotfile of the checkout: {member!r}")
        mounts += ["--mount", f"type=bind,src={source}/{member},dst={target.rstrip('/')}/{member},readonly"]
    return mounts


def _image_config(image: str) -> Dict[str, Any]:
    """An image's runtime config as the seat applies it to its child: env (``K=V`` strings), working dir, user.

    The image is pulled when this daemon does not have it.
    """
    inspected = _run_docker_cli(["docker", "image", "inspect", image], timeout=15)
    if inspected.returncode != 0:
        pulled = _run_docker_cli(["docker", "pull", image], timeout=600)
        if pulled.returncode != 0:
            raise RuntimeError(f"docker pull {image} failed: {(pulled.stderr or pulled.stdout or '').strip()[-300:]}")
        inspected = _run_docker_cli(["docker", "image", "inspect", image], timeout=15)
    try:
        payload = json.loads(inspected.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"docker image inspect {image} answered no JSON: {exc}") from exc
    config = ((payload[0] if payload else {}).get("Config")) or {}
    return {"env": list(config.get("Env") or []), "working_dir": str(config.get("WorkingDir") or ""),
            "user": str(config.get("User") or "")}


class DockerSeatBackend(SeatRegistryHooks):
    """The seat backend of a host whose platform container shares a Docker daemon with its seats.

    A seat id resolves to its container by seat label, a Compose worker's by
    its Compose service. Minted seats are seat registry records on the host
    ``docker-local``: mint, wake, stop and discard go through the shared
    hooks, and ``observe_host`` reads ``docker ps`` so the operator surfaces
    get an ``observed`` here too.
    """

    registry_host_id = "docker-local"
    registry_agent_url = "docker://local"
    @property
    def capabilities(self) -> frozenset:  # type: ignore[override]
        """Host observation, and Valkey sleep when the gateway can hold a stopped tenant Valkey's clients."""
        base = frozenset({Capability.HOST_OBSERVATION})
        return base | {Capability.VALKEY_SLEEP} if self.tenant_valkeys_sleep else base

    def seat_capabilities(self, seat_id: str) -> frozenset:
        """One host: what it provides is what every seat on it gets."""
        return self.capabilities

    # --- SeatBackend protocol: the lifecycle of one seat ---

    def start_seat(self, start: SeatStart) -> Dict[str, Any]:
        """Start one seat: a Compose worker's container from the blank shelf, else a seat minted from its role's reference container.

        A worker, bundle, media or device broker seat is a clone of
        its role's Compose container (``_mint``); a workspace seat is a
        container from the bundle exec image with its volume
        (``_start_workspace_seat``, under the workspace's lock); an MCP
        server seat is a container of its server's own image
        (``_start_mcp_server_seat``). A stopped workspace or tenant Valkey
        wakes as itself.
        """
        if start.role == VALKEY.name:
            with self._workspace_lock(start.seat_id.strip()):
                result = self._start_valkey_seat(start.seat_id, tenant_id=start.tenant_id, options=start.options)
            if result.get("success") and not result.get("shelf"):
                result["shelf"] = start.shelf
            return result
        if start.blank:
            result = self._start_container(start.seat_id)
        elif start.role == MCP_SERVER.name:
            result = self._start_mcp_server_seat(start)
        elif start.role == WORKSPACE.name:
            with self._workspace_lock(start.seat_id.strip()):
                result = self._start_workspace_seat(start.seat_id, tenant_id=start.tenant_id, options=start.options)
        elif _TEMPLATE_ROLE.get(start.role, start.role) not in SEAT_TEMPLATE_SERVICES:
            return {"success": False, "error": f"this backend starts no {start.role!r} seat", "seat_id": start.seat_id}
        else:
            result = self._mint(
                start.seat_id, start.tenant_id, concurrency=start.concurrency, role=start.role,
                bundle_id=str(start.option("bundle_id") or ""),
                image_ref=str(start.option("image_ref") or ""), namespace=str(start.option("namespace") or ""),
                size_class=str(start.option("size_class") or ""),
            )
        if result.get("success") and not result.get("shelf"):
            # The role's shelf (``tenant`` for a worker: it comes up already assigned, so no claim follows).
            result["shelf"] = start.shelf
        return result

    def _start_valkey_seat(self, seat_id: str, *, tenant_id: str, options: Mapping[str, Any]) -> Dict[str, Any]:
        """Mint or wake a tenant's Valkey: a container from the pinned valkey-bundle with its AOF on a named volume.

        The container is limited to its class's memory and vCPUs and runs
        ``maxmemory`` at 60% of it (``noeviction``), as a Firecracker seat
        does. A stopped one wakes with ``docker start`` and reloads its AOF;
        one minted at another class or with another password is re-minted,
        its volume kept. Once it answers, the gateway is told where it is
        (``handoff.write_handoff``).
        """
        import hashlib

        from motet.core.distributed.seats.roles import SIZE_CLASSES, VALKEY_DEFAULT_CLASS, VALKEY_RECORD_FIELDS

        seat, tenant = (seat_id or "").strip(), normalize_tenant_id(tenant_id)
        volume_id, password = str(options.get("volume_id") or ""), str(options.get("valkey_password") or "")
        size_class = str(options.get("size_class") or VALKEY_DEFAULT_CLASS)
        if not (seat and tenant and volume_id and password):
            return {"success": False, "error": "a tenant Valkey start needs a seat id, tenant id, volume id and password"}
        size = SIZE_CLASSES[size_class]
        digest = hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]
        container_name = f"motet-seat-{seat}"
        service: Dict[str, Any] = {"host": container_name, "port": 6379}
        gateway = _valkey_gateway()
        if gateway is not None:
            service["gateway"] = gateway
        method = "docker_start"
        existing = self._get_seat_container(seat)
        if not existing:
            # The name and the volume are the same in every stack on this daemon: another stack's are never taken.
            for kind, held in (("container", _other_stack(_docker_inspect(container_name))),
                               ("volume", _other_stack(_volume_inspect(volume_id)))):
                if held:
                    error = (f"tenant {tenant!r}'s Valkey {kind} name is held by stack {held!r} on this Docker daemon; "
                             f"that stack's seats must be removed there")
                    logger.error("docker_valkey_seat_held_by_other_stack", seat_id=seat, tenant_id=tenant, kind=kind,
                                 stack=held)
                    return {"success": False, "error": error}
        if existing:
            labels = (((_docker_inspect(existing) or {}).get("Config") or {}).get("Labels") or {})
            if labels.get(SEAT_LABEL_SIZE) != size_class or labels.get(SEAT_LABEL_SECRET_DIGEST) != digest:
                logger.info("docker_valkey_seat_reminting", seat_id=seat, tenant_id=tenant,
                            minted_size=labels.get(SEAT_LABEL_SIZE), size=size_class)
                self._remove_containers(existing, seat_id=seat)
                existing = ""
        if existing and self._is_container_running(existing):
            method = "docker_running"
        elif existing:
            started = _run_docker_cli(["docker", "start", existing], timeout=60)
            if started.returncode != 0:
                return {"success": False, "error": _cli_error(started, "docker start")}
        else:
            method = "docker_run"
            made = _run_docker_cli(["docker", "volume", "create", "--label", f"{SEAT_LABEL_TENANT}={tenant}",
                                    *_stack_labels(), volume_id], timeout=60)
            if made.returncode != 0:
                return {"success": False, "error": _cli_error(made, "docker volume create")}
            image = (os.environ.get(VALKEY_IMAGE_ENV) or "valkey/valkey-bundle:9.1.3").strip()
            network = (os.environ.get(VALKEY_NETWORK_ENV) or VALKEY_NETWORK_DEFAULT).strip()
            args: List[str] = [
                "docker", "run", "-d", "--name", container_name, "--network", network,
                *_seat_label_args(seat, VALKEY.name, tenant, {SEAT_LABEL_VOLUME: volume_id, SEAT_LABEL_SIZE: size_class,
                                                              SEAT_LABEL_SECRET_DIGEST: digest}),
                "--memory", f"{size.mem_mib}m", "--cpus", str(size.vcpus), "-v", f"{volume_id}:/data",
                "--restart", "unless-stopped", image, "valkey-server", "--dir", "/data", "--appendonly", "yes",
                "--appendfsync", "everysec", "--save", "", "--maxmemory", str(int(size.mem_mib * 1024 * 1024 * 0.6)),
                "--maxmemory-policy", "noeviction", "--timeout", "0", "--loglevel", "warning", "--requirepass", password,
            ]
            run = _run_docker_cli(args, timeout=300)  # a first mint pulls the image
            if run.returncode != 0:
                error = _cli_error(run, "docker run")
                logger.error("docker_valkey_seat_mint_failed", seat_id=seat, tenant_id=tenant, error=error)
                return {"success": False, "error": error}
        error = _wait_valkey_ready(container_name, password)
        if error:
            return {"success": False, "error": f"tenant {tenant!r}'s Valkey did not answer: {error}"}
        from motet.core.valkey_gateway.handoff import write_handoff

        write_handoff(_valkey_handoff_dir(), tenant, host=container_name, port=6379, password=password)
        if _valkey_control_socket():
            from motet.core.valkey_gateway.control import ask_gateway

            ask_gateway(_valkey_control_socket(), "awake", tenant)
        outcome: Dict[str, Any] = {"success": True, "method": method, "container": container_name, "shelf": VALKEY.name,
                                   "service": service, "volume_id": volume_id, "size_class": size_class,
                                   **({"note": "already_running"} if method == "docker_running" else {})}
        fields = {name: "" for name in VALKEY_RECORD_FIELDS}
        fields.update({"volume_id": volume_id, "size_class": size_class, "service_host": container_name, "service_port": "6379"})
        if gateway is not None:
            fields.update({"gateway_host": str(gateway["host"]), "gateway_port": str(gateway["port"]),
                           "gateway_db": str(gateway["db"])})
        self._registry_start(seat, outcome, role=VALKEY.name, tenant_id=tenant, fields={**fields, "container": container_name})
        logger.info("docker_valkey_seat_ready", seat_id=seat, tenant_id=tenant, method=method, size_class=size_class)
        return outcome

    def _withdraw_valkey_handoff(self, seat_id: str) -> None:
        """A tenant Valkey stopped or removed: the gateway reaches it no longer."""
        from motet.core.distributed.seats.roles import SEAT_ROLES
        from motet.core.valkey_gateway.handoff import remove_handoff

        if not seat_id.startswith(SEAT_ROLES[VALKEY.name].prefix):
            return
        record = self._registry().get(seat_id)
        if record is not None and record.tenant_id:
            remove_handoff(_valkey_handoff_dir(), record.tenant_id)

    @property
    def tenant_valkeys_sleep(self) -> bool:
        """Whether a stopped tenant Valkey sleeps behind its gateway: its control socket is configured, and the
        platform's processes reach it through the gateway (a direct client would find the container stopped)."""
        return bool(_valkey_control_socket()) and _valkey_gateway() is not None

    def _sleep_valkey(self, seat_id: str, tenant_id: str, *, force: bool) -> Dict[str, Any]:
        """Stop a tenant Valkey behind its gateway: quiesced first, its hand-off asleep while its container is stopped."""
        from motet.core.valkey_gateway.control import ask_gateway
        from motet.core.valkey_gateway.handoff import HandoffUrls, write_asleep

        record = self._registry().get(seat_id)
        tenant = (record.tenant_id if record is not None else "") or normalize_tenant_id(tenant_id)
        socket_path = _valkey_control_socket()
        answer = ask_gateway(socket_path, "quiesce", tenant, force=force)
        if not answer.get("ok"):
            return {"success": False, "note": "front_busy", "error": str(answer.get("error") or ""), "outcome": OUTCOME_BUSY}
        password = HandoffUrls(_valkey_handoff_dir()).entry(tenant, fresh=True).password
        try:
            result = self._stop_kept(seat_id, tenant_id)
        except BaseException:
            ask_gateway(socket_path, "resume", tenant)
            raise
        if not result.get("success"):
            ask_gateway(socket_path, "resume", tenant)
            return result
        if password:
            write_asleep(_valkey_handoff_dir(), tenant, password=password)
        ask_gateway(socket_path, "asleep", tenant)
        return result

    def hibernate_seat(
        self, seat_id: str, tenant_id: str, *, force: bool = False, quiesce_wait_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        unsupported(self, Capability.HIBERNATE, "hibernate_seat")

    def stop_seat(self, seat_id: str, timeout_seconds: int = 30, *, tenant_id: str = "", force: bool = False) -> Dict[str, Any]:
        """End a seat's compute: a workspace or tenant Valkey is stopped and kept (``stopped``), any other seat removed (``discarded``).

        Kept, its container is stopped (its gateway pair with it) and the
        record names it in ``fields["container"]``; a start under the seat's
        id picks it back up with its volume. A tenant Valkey on a stack whose
        gateway has a control socket sleeps behind it (``_sleep_valkey``):
        ``busy`` while its clients use it, unless ``force``. A fresh workspace
        is discarded with its volume. A seat whose container is already gone
        answers ``not_running``: kept when it has a volume (a record already
        released keeps its state), else discarded, and either way the
        running seats it owned are stopped.

        A seat with no record is a Compose worker: its container is
        ``docker stop``-ped, as Compose would, and stays Compose's; the
        platform keeps nothing of it (``discarded``, note ``compose_service``).
        """
        from motet.core.distributed.seats.roles import SEAT_ROLES

        record = self._registry().get(seat_id)
        if record is None:
            answer = self._stop_container(seat_id, timeout_seconds)
            return {**answer, "note": "compose_service", "outcome": OUTCOME_DISCARDED} if answer.get("success") else answer
        if not self._get_seat_container(seat_id):
            self._withdraw_valkey_handoff(seat_id)
            if keeps_volume(record):
                # Its container is gone but its volume is not: stopped, so a later discard still finds the volume.
                outcome = self._release(seat_id, {"success": True, "note": "not_running"}, OUTCOME_STOPPED)
            else:
                # A minted seat whose container is gone, with nothing to keep.
                outcome = self._release(seat_id, {"success": True}, OUTCOME_DISCARDED)
            return {"success": True, "note": "not_running", "outcome": outcome}
        if not keeps_volume(record):
            # A fresh workspace goes with its volume; a seat without one is removed.
            return self.discard_seat(seat_id) if is_fresh_workspace(record) else self._remove_seat(seat_id, tenant_id=tenant_id)
        if self.tenant_valkeys_sleep and seat_id.startswith(SEAT_ROLES[VALKEY.name].prefix):
            return self._sleep_valkey(seat_id, tenant_id, force=force)
        self._withdraw_valkey_handoff(seat_id)
        return self._stop_kept(seat_id, tenant_id)

    def _release(self, seat_id: str, result: Dict[str, Any], outcome: str, *,
                 fields: Optional[Dict[str, str]] = None) -> str:
        """Record a stop or discard (``_settle_release``) and stop the running seats the seat owned; the outcome that holds.

        Seats it owned hold what it handed them: they go when it does.
        """
        held, owned = self._settle_release(seat_id, result, outcome, fields=fields)
        for seat in owned:
            logger.info("docker_seat_cascade_stop", owner=seat_id, seat_id=seat)
            self.stop_seat(seat)
        return held

    def restart_seat(self, seat_id: str) -> Dict[str, Any]:
        """Restart a seat's container. Does not update readiness state."""
        return self._restart_container(seat_id)

    # --- SeatBackend protocol: what a Docker host does not provide ---

    def tenant_snapshot_id(self, tenant_id: str) -> Optional[str]:
        """None: there is no shelf. A released worker seat is discarded; the next ensure mints one."""
        return None

    def forget_tenant_snapshot(self, tenant_id: str) -> None:
        """Nothing to forget: a Docker tenant has no versions, only stopped workspace and Valkey containers."""
        return None

    def forget_snapshot(self, snapshot_id: str, volume_id: str = "") -> Dict[str, Any]:
        """Nothing to forget: a Docker host keeps no snapshots. A stopped workspace or Valkey goes with ``discard_seat``."""
        return {"success": True, "note": "no_shelf"}

    def push_snapshot(self, snapshot_id: str = "", *, volume_id: str = "", wait_seconds: float = 0.0,
                      record: Any = None) -> Dict[str, Any]:
        unsupported(self, Capability.MULTI_HOST, "push_snapshot")

    def shelf_status(self) -> Optional[Dict[str, Any]]:
        """What this host runs (its observation); a Docker host keeps no shelf."""
        return self.observe_host()

    def seat_log_tail(self, seat_ids: List[str], *, after: float = 0.0, limit: int = 500) -> List[Dict[str, Any]]:
        unsupported(self, Capability.SEAT_LOGS, "seat_log_tail")

    def running_link(self, seat_id: str) -> Optional[Dict[str, Any]]:
        """A running workspace container's link as its start answers it (the gate's, when gated); None otherwise.

        Reads the container's labels, state and environment; a stopped
        container (or a gated one whose gate is stopped) is None and is not
        started.
        """
        container = self._get_seat_container(seat_id)
        if not container:
            return None
        spec = _docker_inspect(container)
        labels = ((spec or {}).get("Config") or {}).get("Labels") or {}
        if labels.get(SEAT_LABEL_ROLE) != WORKSPACE_ROLE:
            return None
        if self._is_container_running(container) is not True:
            return None
        if labels.get(SEAT_LABEL_NETWORK, "open") != "open":
            gate = f"{container}{WORKSPACE_GATE_SUFFIX}"
            if self._is_container_running(gate) is not True:
                return None
        link = self._workspace_link(container, spec)
        return link if link.get("secret") else None

    def build_bundle_disk(self, oci_image_ref: str, *, size_class: str = "", packages_only: bool = False) -> Dict[str, Any]:
        unsupported(self, Capability.BUNDLE_DISK, "build_bundle_disk")

    def backends(self) -> Dict[str, Any]:
        unsupported(self, Capability.MULTI_HOST, "backends")

    def move_tenant(self, tenant_id: str, host_id: str = "", *, wait_seconds: float = 120.0) -> Dict[str, Any]:
        unsupported(self, Capability.MULTI_HOST, "move_tenant")

    def observe_host(self) -> Optional[Dict[str, Any]]:
        """Every minted seat container, running or stopped, from ``docker ps``; None when the daemon cannot be asked.

        ``stale_seat_ids`` are the running seats a deploy has left on the
        previous image: still serving, re-minted at their next wake.
        """
        fmt = "\t".join(
            ("{{.Label \"" + SEAT_LABEL_ID + "\"}}", "{{.Label \"" + SEAT_LABEL_ROLE + "\"}}", "{{.Label \"" + SEAT_LABEL_TENANT + "\"}}", "{{.Names}}",
             "{{.Label \"" + SEAT_LABEL_STACK + "\"}}")
        )
        seats: List[Dict[str, Any]] = []
        stopped: List[str] = []
        project = _compose_project()
        for running_only in (True, False):
            args = ["docker", "ps", *([] if running_only else ["-a"]), "--filter", f"label={SEAT_LABEL_ID}", "--format", fmt]
            result = _run_docker_cli(args, timeout=15)
            if result.returncode != 0:
                return None
            rows = [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
            # A bundle seat's bundle container carries the seat's id and its own role: not a seat.
            rows = [r for r in rows if len(r) < 2 or r[1] != BUNDLE_PROCESS_ROLE]
            # Another stack's seats on the same daemon are not this host's to observe.
            rows = [r for r in rows if _stack_is_ours(r[4] if len(r) > 4 else "", project)]
            if running_only:
                seats = [
                    {"seat_id": r[0], "role": r[1] if len(r) > 1 else "", "tenant_id": r[2] if len(r) > 2 else "", "container": r[3] if len(r) > 3 else ""}
                    for r in rows if r and r[0]
                ]
            else:
                running_ids = {s["seat_id"] for s in seats}
                stopped = sorted(r[0] for r in rows if r and r[0] and r[0] not in running_ids)
        return {
            "running_seat_ids": sorted(s["seat_id"] for s in seats),
            "stopped_seat_ids": stopped,
            "stale_seat_ids": self._stale_running_seats(seats),
            # A replacement runs the image Compose has now: nothing to recut.
            "stale_goldens": [],
            "seats": seats,
            "vault_mode": "compose",  # a Docker seat inherits the Compose worker's vault access
        }

    def _start_container(self, worker_id: str) -> Dict[str, Any]:
        """Start a worker's existing container if stopped (a Compose worker). Does not update readiness state.

        The container already exists with the size its Compose definition
        gave it; per-tenant sizing lands on a minted seat (``_mint``).
        """
        try:
            container_name = self._get_worker_container(worker_id)
            if not container_name:
                logger.warning("docker_worker_container_not_found", worker_id=worker_id, action="start")
                return {"success": False, "error": "Could not find worker container"}
            if self._is_container_running(container_name):
                return {"success": True, "method": "docker_start", "container": container_name, "note": "already_running"}
            result = _run_docker_cli(["docker", "start", container_name], timeout=60)
            if result.returncode == 0:
                return {"success": True, "method": "docker_start", "container": container_name}
            error = _cli_error(result, "docker start")
            logger.warning("docker_worker_container_start_failed", worker_id=worker_id, container=container_name, error=error)
            return {"success": False, "error": error}
        except Exception as e:
            logger.warning("docker_worker_container_start_failed", worker_id=worker_id, error=str(e),
                           error_type=type(e).__name__, exc_info=True)
            return {"success": False, "error": str(e)}

    def _stop_container(self, worker_id: str, timeout_seconds: int = 30) -> Dict[str, Any]:
        """``docker stop`` a worker's container (a Compose worker); one already stopped is left alone."""
        try:
            container_name = self._get_worker_container(worker_id)
            if not container_name:
                logger.warning("docker_worker_container_not_found", worker_id=worker_id, action="stop")
                return {"success": False, "error": "Could not find worker container"}
            if self._is_container_running(container_name) is False:
                return {"success": True, "method": "docker_stop", "container": container_name, "note": "already_stopped"}
            result = _run_docker_cli(["docker", "stop", "-t", str(timeout_seconds), container_name], timeout=60)
            if result.returncode == 0:
                return {"success": True, "method": "docker_stop", "container": container_name}
            error = _cli_error(result, "docker stop")
            logger.warning("docker_worker_container_stop_failed", worker_id=worker_id, container=container_name, error=error)
            return {"success": False, "error": error}
        except Exception as e:
            logger.warning("docker_worker_container_stop_failed", worker_id=worker_id, error=str(e),
                           error_type=type(e).__name__, exc_info=True)
            return {"success": False, "error": str(e)}

    def _restart_container(self, worker_id: str) -> Dict[str, Any]:
        """``docker restart`` a worker's or seat's container."""
        try:
            container_name = self._get_worker_container(worker_id)
            if not container_name:
                logger.warning("docker_worker_container_not_found", worker_id=worker_id, action="restart")
                return {"success": False, "error": "Could not find worker container"}
            result = _run_docker_cli(["docker", "restart", container_name], timeout=60)
            if result.returncode == 0:
                return {"success": True, "method": "docker_restart", "container": container_name}
            error = _cli_error(result, "docker restart")
            logger.warning("docker_worker_container_restart_failed", worker_id=worker_id, container=container_name, error=error)
            return {"success": False, "error": error}
        except Exception as e:
            logger.warning("docker_worker_container_restart_failed", worker_id=worker_id, error=str(e),
                           error_type=type(e).__name__, exc_info=True)
            return {"success": False, "error": str(e)}

    def _get_worker_container(self, worker_id: str) -> Optional[str]:
        """Docker container name for a worker: its seat label, else its Compose service in this project; None when neither.

        A minted seat has no Compose service, so none of the name-shaped
        lookups can see it: its seat label is the only handle. A Compose
        worker is ``worker-<n>`` (local Compose) or ``worker<n>`` (EC2).
        """
        seat = self._get_seat_container(worker_id)
        if seat:
            return seat
        try:
            from ...workers.worker_utils import extract_hostname_from_worker_id

            hostname = extract_hostname_from_worker_id(worker_id) or worker_id
            candidate_services: List[str] = []
            if hostname.startswith("worker") and hostname[len("worker"):].isdigit():
                suffix = hostname[len("worker"):]
                candidate_services = [f"worker-{suffix}", f"worker{suffix}"]
            elif hostname.startswith("worker-"):
                candidate_services = [hostname]
            for service_name in candidate_services:
                result = _run_docker_cli(
                    ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.service={service_name}",
                     *_project_filter(), "--format", "{{.Names}}"],
                    timeout=10,
                )
                if result.returncode == 0:
                    names = [name.strip() for name in result.stdout.splitlines() if name.strip()]
                    if names:
                        return names[0]
        except Exception as e:
            logger.warning("docker_worker_container_lookup_failed", worker_id=worker_id, error=str(e),
                           error_type=type(e).__name__, exc_info=True)
        return None

    @staticmethod
    def _template_image(role: str) -> str:
        """Image id of the role's reference container now; "" when it cannot be told."""
        template = _resolve_seat_template(role)
        spec = _docker_inspect(template) if template else None
        return str((spec or {}).get("Image") or "")

    def _stopped_seat_is_stale(self, container: str, role: str) -> bool:
        """Was this seat minted from an image the role's template no longer runs?

        Compared by image id, not tag: EC2 tags every deploy with the commit
        and the local stack keeps ``:local``. Unknown on either side is not
        stale, so a template that cannot be inspected still wakes the seat.
        """
        wanted = self._template_image(role)
        have = str((_docker_inspect(container) or {}).get("Image") or "")
        return bool(wanted and have and wanted != have)

    @staticmethod
    def _stopped_seat_grant_settings_changed(container: str, tenant: str) -> bool:
        """Does this stopped seat hold another user grant mode or other keys than its tenant's now?

        A seat without a mode in its environment runs with grants off. A
        container that cannot be inspected is not counted as changed, so it
        still wakes.
        """
        spec = _docker_inspect(container)
        if spec is None:
            return False
        have = _container_env(spec)
        wanted = dict(entry.split("=", 1) for entry in _grant_env(tenant))
        if (have.get(GRANT_MODE_ENV) or "off") != wanted[GRANT_MODE_ENV]:
            return True
        return have.get(GRANT_JWKS_ENV, "") != wanted.get(GRANT_JWKS_ENV, "")

    def _stale_running_seats(self, seats: List[Dict[str, Any]]) -> List[str]:
        """Running seats whose image is not their role's template image now.

        They keep serving, as a Firecracker seat keeps its old guest code
        until it hibernates; their next start re-mints them. Reported so the
        seat surfaces can say which seats a deploy has left behind.
        """
        names = [s["container"] for s in seats if s.get("container")]
        if not names:
            return []
        result = _run_docker_cli(
            ["docker", "inspect", "-f", '{{index .Config.Labels "' + SEAT_LABEL_ID + '"}}\t{{.Image}}', *names],
            timeout=15,
        )
        if result.returncode != 0:
            return []
        images = dict(line.split("\t", 1) for line in result.stdout.splitlines() if "\t" in line)
        wanted: Dict[str, str] = {}
        stale: List[str] = []
        for seat in seats:
            role = str(seat.get("role") or WORKER_ROLE)
            if role in (BUNDLE_SEAT_ROLE, VALKEY.name, MCP_SERVER.name):
                # Its image is a pin (the bundle's, the valkey-bundle, the MCP server's), never the template's.
                continue
            if role not in wanted:
                wanted[role] = self._template_image(role)
            have = images.get(seat["seat_id"], "")
            if wanted[role] and have and have != wanted[role]:
                stale.append(seat["seat_id"])
        return sorted(stale)

    def _get_seat_container(self, seat_id: str) -> Optional[str]:
        """Container minted for this seat id, running or stopped, else None."""
        sid = (seat_id or "").strip()
        if not sid:
            return None
        result = _run_docker_cli(
            [
                "docker", "ps", "-a",
                "--filter", f"label={SEAT_LABEL_ID}={sid}",
                "--format", "{{.Names}}\t{{.Label \"" + SEAT_LABEL_STACK + "\"}}",
            ],
            timeout=10,
        )
        if result.returncode != 0:
            return None
        rows = [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
        project = _compose_project()
        names = [r[0].strip() for r in rows
                 if not r[0].strip().endswith(BUNDLE_CONTAINER_SUFFIX) and _stack_is_ours(r[1] if len(r) > 1 else "", project)]
        return names[0] if names else None

    @staticmethod
    def _bundle_container(container: str) -> Optional[str]:
        """The bundle container paired with a bundle seat's runtime container, when it exists."""
        name = f"{container}{BUNDLE_CONTAINER_SUFFIX}"
        return name if _docker_inspect(name) is not None else None

    @staticmethod
    def _paired_container(container: str) -> Optional[str]:
        """The container that stops, wakes and goes with this one: a bundle seat's bundle container, a gated workspace's gate."""
        for suffix in (BUNDLE_CONTAINER_SUFFIX, WORKSPACE_GATE_SUFFIX):
            name = f"{container}{suffix}"
            if _docker_inspect(name) is not None:
                return name
        return None

    @staticmethod
    def _run_volume(seat_id: str) -> str:
        """The volume a pair shares for its session socket."""
        return f"motet-seat-{seat_id}-run"

    def _remove_containers(self, container: str, *, seat_id: str = "", run_volume: bool = False) -> str:
        """``docker rm -f`` a seat's container and its pair (the pair first), then their shared run volume; the error, or "".

        The run volume goes when there was a pair, or with ``run_volume``
        (a bundle seat whose bundle container is already gone, a seat
        without a named volume). Nothing is removed when either container
        is one ``_removal_refusal`` refuses: another stack's, or one
        labelled with a stack while this backend cannot tell its own.
        """
        seat_id = seat_id or container.removeprefix("motet-seat-")
        paired = self._paired_container(container)
        for name in (paired, container):
            refused = _removal_refusal(_docker_inspect(name)) if name else ""
            if refused:
                logger.warning("docker_seat_container_kept", seat_id=seat_id, container=name, reason=refused)
                return f"seat container {name!r} was not removed: {refused}"
        if paired:
            gone = _run_docker_cli(["docker", "rm", "-f", paired], timeout=60)
            if gone.returncode != 0:
                logger.warning("docker_seat_container_rm_failed", seat_id=seat_id, container=paired,
                               error=_cli_error(gone, "docker rm"))
        removed = _run_docker_cli(["docker", "rm", "-f", container], timeout=60)
        if removed.returncode != 0:
            error = _cli_error(removed, "docker rm")
            logger.warning("docker_seat_container_rm_failed", seat_id=seat_id, container=container, error=error)
            return error
        if paired or run_volume:
            _remove_volume(self._run_volume(seat_id))
        return ""

    def running_seat_ids(self) -> Optional[set]:
        """Seat ids whose container is actually running, or None if unknowable.

        Lets ghost-row reconciliation work on Docker: a seat destroyed (or
        removed by ``compose down``) leaves its readiness row behind until the
        heartbeat expires, and ``ensure_tenant_seat`` would otherwise hand
        that row back as ``already_seated`` and route work at a container that
        no longer exists.

        Returning None means "cannot tell", which callers treat as "keep
        trusting the roster" - the safe direction.
        """
        try:
            result = _run_docker_cli(
                [
                    "docker", "ps",
                    "--filter", f"label={SEAT_LABEL_ID}",
                    "--format", "{{.Label \"" + SEAT_LABEL_ID + "\"}}\t{{.Label \"" + SEAT_LABEL_STACK + "\"}}",
                ],
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            # The API process reads the roster too and has no Docker CLI.
            logger.debug("docker_running_seat_ids_unavailable", error=str(exc), error_type=type(exc).__name__)
            return None
        if result.returncode != 0:
            return None
        rows = [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
        project = _compose_project()
        return {r[0].strip() for r in rows if r[0].strip() and _stack_is_ours(r[1] if len(r) > 1 else "", project)}

    def _stop_kept(self, seat_id: str, tenant_id: str = "") -> Dict[str, Any]:
        """Stop a seat's container without destroying it, its pair with it, and record it ``stopped`` by its container."""
        container = self._get_seat_container(seat_id)
        if not container:
            return {"success": False, "error": f"No seat container for {seat_id!r}"}
        result = _run_docker_cli(["docker", "stop", container], timeout=60)
        if result.returncode != 0:
            error = _cli_error(result, "docker stop")
            logger.warning("docker_seat_stop_failed", seat_id=seat_id, container=container, error=error)
            return {"success": False, "error": error}
        paired = self._paired_container(container)
        if paired:
            # The pair stops as one seat: a workspace's gate goes with it.
            stopped = _run_docker_cli(["docker", "stop", "-t", "5", paired], timeout=60)
            if stopped.returncode != 0:
                logger.warning("docker_seat_stop_failed", seat_id=seat_id, container=paired,
                               error=_cli_error(stopped, "docker stop"))
        logger.info("docker_seat_stopped", seat_id=seat_id, tenant_id=tenant_id, container=container, paired=paired or "")
        outcome = {"success": True, "method": "docker_stop", "container": container, "outcome": OUTCOME_STOPPED}
        self._release(seat_id, outcome, OUTCOME_STOPPED, fields={"container": container})
        return outcome

    def discard_seat(self, seat_id: str, volume_id: str = "") -> Dict[str, Any]:
        """Remove a seat for good: its container (running or stopped), its pair and run volume, and its named volume; the record goes.

        The volume is the record's (``volume_for``) unless ``volume_id`` names
        it. When the volume cannot be removed the record stays, stopped on
        its container, so a later discard can finish. A seat with no
        container is already gone (``discarded``).
        """
        if not volume_id:
            try:
                volume_id = volume_for(self._registry().get(seat_id))
            except Exception as e:
                logger.warning("docker_seat_record_unreadable", seat_id=seat_id, error=str(e))
        return self._remove_seat(seat_id, volume_id=volume_id)

    def _remove_seat(self, seat_id: str, *, tenant_id: str = "", volume_id: str = "") -> Dict[str, Any]:
        """``docker rm -f`` a seat's container (its pair and run volume with it), then ``volume_id``; the record goes.

        A volume another stack owns (``_removal_refusal``) stays with its
        stack while this stack's record goes. A volume that cannot be
        removed keeps the record, ``stopped``, for the next discard. The
        running seats the seat owned are stopped.
        """
        self._withdraw_valkey_handoff(seat_id)
        container = self._get_seat_container(seat_id) or ""
        if container:
            # A seat without a named volume may still have a run volume (a bundle seat); a workspace without a gate has none.
            error = self._remove_containers(container, seat_id=seat_id, run_volume=not volume_id)
            if error:
                return {"success": False, "error": error}
        outcome: Dict[str, Any] = {"success": True, "method": "docker_rm", "container": container, "outcome": OUTCOME_DISCARDED}
        if volume_id:
            removed, error = _remove_volume(volume_id)
            if error:
                # The record stays for the next discard: stopped (its container is gone; its volume is not).
                self._release(seat_id, {"success": True}, OUTCOME_STOPPED)
                return {"success": False, "error": error, "container": container}
            if removed:
                outcome["volume_deleted"] = True
            else:
                volume_id = ""
        logger.info("docker_seat_discarded", seat_id=seat_id, tenant_id=tenant_id, container=container, volume_id=volume_id or None)
        self._release(seat_id, outcome, OUTCOME_DISCARDED)
        return outcome

    def _is_container_running(self, container_name: str) -> Optional[bool]:
        """True when the container is running, False when it is not, None when Docker cannot say (logged)."""
        try:
            result = _run_docker_cli(["docker", "inspect", "-f", "{{.State.Running}}", container_name], timeout=10)
        except Exception as e:
            logger.warning("docker_container_state_unreadable", container=container_name, error=str(e),
                           error_type=type(e).__name__, exc_info=True)
            return None
        if result.returncode != 0:
            logger.warning("docker_container_state_unreadable", container=container_name,
                           error=_cli_error(result, "docker inspect"))
            return None
        return result.stdout.strip().lower() == "true"


    # --- Seat minting ------------------------------------------------------
    #
    # A seat of role R is a clone of R's reference container. There is no
    # hibernate here: a container is running or it is not, so a released
    # Docker seat is discarded, or stopped and woken as itself when it keeps
    # a named volume (``stop_seat``); never snapshotted.

    def vault_mode(self) -> str:
        """How this backend's seats reach the vault: ``lease`` or ``master_key``."""
        return docker_seat_vault_mode()

    def _lease_mode_for(self, role: str) -> bool:
        from motet.core.distributed.seats.registry import role_has_vault_access

        return self.vault_mode() == "lease" and role_has_vault_access(role)

    def _mint(
        self,
        worker_id: str,
        tenant_id: str,
        *,
        concurrency: int = 0,
        role: str = WORKER_ROLE,
        bundle_id: str = "",
        image_ref: str = "",
        namespace: str = "",
        size_class: str = "",
    ) -> Dict[str, Any]:
        """Mint (or wake) a seat for ``tenant_id`` by cloning this role's Compose container.

        A ``bundle`` seat is a pair: the runtime container clones the
        worker's (its image, network, binds and command) with
        ``MOTET_WORKER_BUNDLE_ID`` and without the Docker socket, and the
        bundle container runs ``image_ref`` (the hosted bundle's pinned
        worker image) with the bundle process, unprivileged and read-only,
        sharing the session socket and the code. The pair starts and goes as
        one seat; a seat whose bundle container runs another image is
        re-minted.

        The seat comes up **already assigned**, which is the same contract as
        a Firecracker tenant-snapshot restore: ``start_seat`` labels the
        answer with the role's shelf (``tenant`` for a worker) and
        ``ensure_tenant_seat`` waits for the assignment rather than issuing a
        claim.
        ``SeatStart.cpu_weight`` is a host scheduler weight with no Docker
        equivalent and is not read here.
        """
        seat_id = (worker_id or "").strip()
        tenant = normalize_tenant_id(tenant_id)
        if not seat_id or not tenant:
            return {"success": False, "error": "a Docker seat start needs a seat id and tenant id"}
        bundle_fields: Dict[str, str] = {}
        bundle_size: Optional[SizeClass] = None
        if role == BUNDLE_SEAT_ROLE:
            if not bundle_id or not image_ref:
                return {"success": False, "error": "a bundle seat needs its bundle id and pinned image"}
            bundle_fields = {"bundle_id": bundle_id, "image_ref": image_ref, "namespace": namespace}
            bundle_size = _bundle_size(size_class)
        slots = int(concurrency or 0)

        def _done(outcome: Dict[str, Any]) -> Dict[str, Any]:
            container = str(outcome.get("container") or "")
            if bundle_size is not None:
                # What the seat holds of its organization's seat memory: its class's.
                outcome.setdefault("size_class", bundle_size.name)
                outcome.setdefault("mem_mib", bundle_size.mem_mib)
            self._registry_start(seat_id, outcome, role=role, tenant_id=tenant, slots=slots,
                                 fields={**bundle_fields, **({"container": container} if container else {})})
            return outcome

        woken, reminted = self._wake_minted(seat_id, tenant, role=role, image_ref=image_ref,
                                            size_class=bundle_size.name if bundle_size is not None else "")
        if woken is not None:
            return _done(woken)

        template = _resolve_seat_template(role)
        if not template:
            env_name = SEAT_TEMPLATE_ENV.format(role=role.upper())
            return {
                "success": False,
                "error": (
                    f"No reference container for seat role {role!r}. Start the "
                    f"Compose service it clones, or set {env_name} to a container name."
                ),
            }
        spec = _docker_inspect(template)
        if not spec:
            return {"success": False, "error": f"Could not inspect seat template {template!r}"}
        host_config = spec.get("HostConfig") or {}
        container_name = f"motet-seat-{seat_id}"

        lease = ""
        if self._lease_mode_for(role):
            # Lease mode: the seat gets a tenant-scoped lease (never the
            # master key); the start fails closed without one.
            registry = self._registry()
            lease = registry.reserve(seat_id, role=role, tenant_id=tenant,
                                     host_id=self._registry_host(registry).host_id, fields=bundle_fields) or ""
            if not lease:
                return {"success": False, "error": f"no vault lease for seat {seat_id!r} (role {role!r})"}

        network = str(host_config.get("NetworkMode") or "").strip()
        drop_binds = _BUNDLE_SEAT_BIND_DROP if role == BUNDLE_SEAT_ROLE else frozenset()
        runtime_binds = _seat_binds(host_config.get("Binds"), seat_id, drop=drop_binds)
        args = self._clone_run_args(
            spec, container_name, seat_id=seat_id, tenant=tenant, role=role, network=network,
            runtime_binds=runtime_binds, slots=slots, lease=lease, bundle_id=bundle_id,
            image_ref=image_ref, size_class=bundle_size.name if bundle_size is not None else "",
        )
        result = _run_docker_cli(args, timeout=120)
        if result.returncode != 0:
            error = _cli_error(result, "docker run")
            logger.error(
                "docker_seat_mint_failed",
                seat_id=seat_id, tenant_id=tenant, role=role,
                template=template, error=error,
            )
            if lease:
                # The reserved lease must not outlive a seat that never ran.
                self._registry().record_discard(seat_id)
            return {"success": False, "error": error}

        self._join_template_networks(spec, container_name, seat_id=seat_id, primary=network or "default")
        if role == BUNDLE_SEAT_ROLE:
            started = self._start_bundle_container(
                container_name, seat_id=seat_id, tenant=tenant, bundle_id=bundle_id, image_ref=image_ref,
                size=bundle_size or _bundle_size(""), slots=slots, network=network, runtime_binds=runtime_binds,
                restart=str((host_config.get("RestartPolicy") or {}).get("Name") or ""),
            )
            if not started.get("success"):
                logger.error("docker_bundle_container_mint_failed", seat_id=seat_id, tenant_id=tenant,
                             bundle_id=bundle_id, error=started.get("error"))
                self._remove_containers(container_name, seat_id=seat_id, run_volume=True)
                if lease:
                    self._registry().record_discard(seat_id)
                return {"success": False, "error": f"bundle container: {started.get('error')}"}
        logger.info(
            "docker_seat_minted",
            seat_id=seat_id, tenant_id=tenant, role=role,
            template=template, container=container_name, slots=slots,
        )
        outcome: Dict[str, Any] = {
            "success": True,
            "method": "docker_run",
            "container": container_name,
            "template": template,
        }
        if reminted:
            outcome["reminted"] = reminted
        return _done(outcome)

    def _wake_minted(self, seat_id: str, tenant: str, *, role: str, image_ref: str,
                     size_class: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
        """Use the seat's existing container if it can serve; (its answer, "") or (None, why a mint must replace it).

        A stopped container still carries its tenant in its environment, so
        waking one is a restart, not a re-claim; its pair starts with it. It
        is re-minted instead when a publish pinned another image, when a
        bundle seat's start names another size class than it was minted at
        (running or not, as a Firecracker bundle seat is), when it
        would wake with a lease the stop revoked (lease mode), when a deploy
        replaced its template's image, when its tenant's user grant mode or
        the grant keys changed since it was minted, or when it will not start. No
        container answers (None, "").
        """
        existing = self._get_seat_container(seat_id)
        if not existing:
            return None, ""
        run_volume = role == BUNDLE_SEAT_ROLE
        if image_ref and self._seat_image_ref(existing) != image_ref:
            # A publish pinned a new image: the bundle's packages changed.
            logger.info("docker_seat_image_changed_reminting", seat_id=seat_id, tenant_id=tenant, role=role,
                        image_ref=image_ref)
            self._remove_containers(existing, seat_id=seat_id, run_volume=run_volume)
            return None, "image_changed"
        if size_class and self._seat_size(existing) != size_class:
            # The install chose another class: the bundle container's limits are set at its run.
            logger.info("docker_seat_class_changed_reminting", seat_id=seat_id, tenant_id=tenant, role=role,
                        was=self._seat_size(existing), size_class=size_class)
            self._remove_containers(existing, seat_id=seat_id, run_volume=run_volume)
            return None, "class_changed"
        if self._is_container_running(existing):
            return {"success": True, "method": "docker_running", "container": existing, "note": "already_running"}, ""
        if self._lease_mode_for(role):
            # The stopped container's environment holds the lease it was
            # minted with, revoked when it stopped: mint it again with a
            # fresh one rather than wake it with a dead credential.
            logger.info("docker_seat_reminting_for_lease", seat_id=seat_id, tenant_id=tenant, role=role)
            self._remove_containers(existing, seat_id=seat_id, run_volume=run_volume)
            return None, "lease"
        if not image_ref and self._stopped_seat_is_stale(existing, role):
            # A deploy replaced the image the seat was minted from. A stopped
            # seat woken as itself would serve the old code for as long as it
            # lived (a Firecracker seat has the guest code stamp for this: a
            # stale tenant snapshot falls back to the golden). Re-mint it
            # from today's template instead.
            logger.info("docker_seat_stale_reminting", seat_id=seat_id, tenant_id=tenant, container=existing, role=role)
            self._remove_containers(existing, seat_id=seat_id, run_volume=run_volume)
            return None, "stale_image"
        if self._stopped_seat_grant_settings_changed(existing, tenant):
            # The container's environment holds the grant mode and keys it was
            # minted with. A Firecracker seat gets today's on every wake; a
            # stopped container cannot, so it is minted again with them.
            logger.info("docker_seat_grant_settings_changed_reminting", seat_id=seat_id, tenant_id=tenant, role=role)
            self._remove_containers(existing, seat_id=seat_id, run_volume=run_volume)
            return None, "grant_settings"
        result = _run_docker_cli(["docker", "start", existing], timeout=60)
        if result.returncode == 0:
            paired = self._bundle_container(existing)
            if paired:
                started = _run_docker_cli(["docker", "start", paired], timeout=60)
                if started.returncode != 0:
                    logger.warning("docker_bundle_container_start_failed", seat_id=seat_id, container=paired,
                                   error=_cli_error(started, "docker start"))
            logger.info("docker_seat_resumed", seat_id=seat_id, tenant_id=tenant, container=existing)
            return {"success": True, "method": "docker_start", "container": existing, "resumed": True}, ""
        logger.warning("docker_seat_resume_failed_reminting", seat_id=seat_id, container=existing,
                       error=_cli_error(result, "docker start"))
        self._remove_containers(existing, seat_id=seat_id, run_volume=run_volume)
        return None, "start_failed"

    def _clone_run_args(
        self,
        spec: Dict[str, Any],
        container_name: str,
        *,
        seat_id: str,
        tenant: str,
        role: str,
        network: str,
        runtime_binds: List[str],
        slots: int,
        lease: str,
        bundle_id: str,
        image_ref: str,
        size_class: str = "",
    ) -> List[str]:
        """The ``docker run`` of a seat cloned from its role's template (``spec``, its ``docker inspect``).

        Labelled as the seat (the image's Compose labels blanked), on the
        template's network and extra hosts, with ``runtime_binds``, the
        seat's env (``_seat_env``), its log inbox and the template's restart
        policy and command (``--max-async-tasks`` at ``slots``). Published
        ports are dropped: seats are reached over the Compose network, and
        inheriting host bindings would collide. A bundle seat's runtime
        container runs the worker's image and shares the session volume;
        any other seat runs ``image_ref`` when given.
        """
        config = spec.get("Config") or {}
        host_config = spec.get("HostConfig") or {}
        args: List[str] = [
            "docker", "run", "-d", "--name", container_name,
            *_seat_label_args(seat_id, role, tenant, {
                **({SEAT_LABEL_IMAGE_REF: image_ref} if image_ref else {}),
                **({SEAT_LABEL_SIZE: size_class} if size_class else {}),
            } or None),
            *_blank_compose_label_args(),
        ]
        if network and network not in ("default", "host"):
            args += ["--network", network]
        args += _extra_host_args(host_config)
        for bind in runtime_binds:
            args += ["-v", bind]
        if role == BUNDLE_SEAT_ROLE:
            # The pair shares the session socket on a volume; the runtime unpacks
            # the bundle's code where the bundle container reads it.
            args += ["-v", f"{self._run_volume(seat_id)}:{BUNDLE_SOCKET_DIR}"]
            args += ["-e", "MOTET_BUNDLE_PROCESS_LAUNCHER=attach", "-e", f"MOTET_BUNDLE_PROCESS_SOCKET_DIR={BUNDLE_SOCKET_DIR}"]
        for env_entry in _seat_env(
            config.get("Env") or [],
            seat_id=seat_id,
            tenant_id=tenant,
            role=role,
            concurrency=slots,
            lease=lease,
            vault_resolve_url=docker_seat_vault_resolve_url(),
            bundle_id=bundle_id if role == BUNDLE_SEAT_ROLE else "",
            grant_env=_grant_env(tenant),
        ):
            args += ["-e", env_entry]
        # The tenant channel of the seat's logs, on a local stack (a bundle's runtime container writes the bundle's).
        args += _seat_log_args(host_config.get("Binds"), seat_id, tenant, role)
        restart = str((host_config.get("RestartPolicy") or {}).get("Name") or "")
        if restart:
            args += ["--restart", restart]
        template_image = str(config.get("Image") or "").strip()
        args.append(template_image if role == BUNDLE_SEAT_ROLE else (image_ref or template_image))
        entry_cmd = _seat_cmd(config.get("Cmd"), slots)
        if entry_cmd:
            args += [str(part) for part in entry_cmd]
        return args

    @staticmethod
    def _join_template_networks(spec: Dict[str, Any], container: str, *, seat_id: str, primary: str) -> None:
        """Connect a clone to the template's other networks (a worker on the Compose network and the workspaces bridge): ``docker run`` takes one."""
        for extra in sorted((spec.get("NetworkSettings") or {}).get("Networks") or {}):
            if extra != primary:
                joined = _run_docker_cli(["docker", "network", "connect", extra, container], timeout=30)
                if joined.returncode != 0:
                    logger.warning("docker_seat_network_connect_failed", seat_id=seat_id, network=extra,
                                   error=_cli_error(joined, "docker network connect"))

    @staticmethod
    def _bind_source(binds: List[str], dest: str) -> str:
        """The host side of the bind mounted at ``dest``; "" when there is none."""
        for bind in binds:
            parts = bind.split(":")
            if len(parts) >= 2 and parts[1] == dest:
                return parts[0]
        return ""

    def _start_bundle_container(
        self,
        container: str,
        *,
        seat_id: str,
        tenant: str,
        bundle_id: str,
        image_ref: str,
        size: SizeClass,
        slots: int,
        network: str,
        runtime_binds: List[str],
        restart: str = "",
    ) -> Dict[str, Any]:
        """The pair's bundle container: the pinned image, unprivileged, read-only, no socket, no checkout.

        Its limits are the seat's class's (``_bundle_container_limits``):
        the bundle process's memory, which a Node bundle's heap and
        ``MOTET_BUNDLE_PROCESS_MEMORY_MIB`` follow, and the class's CPUs.

        It has no network (``--network none``): its HTTP(S) leaves through
        the runtime's egress proxy on the session volume, so the Compose
        network's services (Valkey, the API) are out of its reach. It
        shares the session volume with the runtime container and reads
        the code the runtime unpacked (the runtime's ``/tmp/imf_bundles``
        bind, read-only at ``/bundle``). Its init keeps the bundle process
        running; the runtime connects to nothing and starts nothing. The
        image names its runtime (``dev.motet.bundle.runtime``), and the
        process is the host of the SDK in the image's own packages on the
        image's interpreter (``launcher.container_host_argv``): a Python
        bundle's isolated to those packages, a Node bundle's TypeScript
        host with ``NODE_USE_ENV_PROXY=1``. Nothing of the runtime
        container's SDK or checkout reaches it.
        """
        from motet.core.bundles.process.launcher import ENV_MEMORY_MIB
        from motet.core.distributed.seats.roles import bundle_process_memory_mib

        name = f"{container}{BUNDLE_CONTAINER_SUFFIX}"
        memory_mib = bundle_process_memory_mib(size.name)
        code_source = self._bind_source(runtime_binds, "/tmp/imf_bundles")
        if not code_source:
            return {"success": False, "error": "the runtime container has no /tmp/imf_bundles bind to share with the bundle container"}
        args: List[str] = [
            "docker", "run", "-d", "--name", name,
            *_seat_label_args(seat_id, BUNDLE_PROCESS_ROLE, tenant,
                              {SEAT_LABEL_IMAGE_REF: image_ref, SEAT_LABEL_SIZE: size.name}),
            *_blank_compose_label_args(),
            "--user", BUNDLE_PROCESS_USER,
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,size=256m",
            "--tmpfs", "/home:rw,nosuid,size=64m",
            *_bundle_container_limits(size),
            "-v", f"{self._run_volume(seat_id)}:{BUNDLE_SOCKET_DIR}",
            "-v", f"{code_source}:{BUNDLE_CODE_DIR}:ro",
            "-e", f"MOTET_WORKER_BUNDLE_ID={bundle_id}",
            # The init appends the process's output beside the socket; the runtime reads the bundle's own lines.
            "-e", f"MOTET_BUNDLE_OUTPUT_FILE={BUNDLE_SOCKET_DIR}/{BUNDLE_OUTPUT_FILE_NAME}",
            "-e", "HOME=/tmp",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONUNBUFFERED=1",
            "-e", f"{ENV_MEMORY_MIB}={memory_mib}",
            # No network of its own: HTTP(S) leaves through the runtime's egress proxy on the shared volume.
            "--network", "none",
        ]
        from motet.core.bundles.process.launcher import container_host_argv, egress_env, runtime_env

        from motet_sdk.bundle_runtimes import container_init_argv

        # The image names its runtime (each recipe labels it).
        runtime = self._image_runtime(image_ref)
        for key, value in {**egress_env(BUNDLE_SOCKET_DIR), **runtime_env(runtime)}.items():
            args += ["-e", f"{key}={value}"]
        if restart:
            args += ["--restart", restart]
        args.append(image_ref)
        args += container_init_argv(runtime, container_host_argv(
            runtime, socket_path=f"{BUNDLE_SOCKET_DIR}/session.sock", bundle_dir=f"{BUNDLE_CODE_DIR}/{bundle_id}",
            bundle_id=bundle_id, slots=max(1, int(slots or 0) or 8), memory_mib=memory_mib))
        result = _run_docker_cli(args, timeout=120)
        if result.returncode != 0:
            return {"success": False, "error": _cli_error(result, "docker run")}
        logger.info("docker_bundle_container_minted", seat_id=seat_id, tenant_id=tenant, bundle_id=bundle_id,
                    container=name, image_ref=image_ref, runtime=runtime,
                    size_class=size.name, memory_mib=memory_mib)
        return {"success": True, "container": name}

    @staticmethod
    def _image_runtime(image_ref: str) -> str:
        """The runtime a bundle image's label names (``dev.motet.bundle.runtime``); the default runtime when none."""
        from motet_sdk.bundle_build import RUNTIME_LABEL
        from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME

        result = _run_docker_cli(["docker", "image", "inspect", "--format",
                                  f'{{{{index .Config.Labels "{RUNTIME_LABEL}"}}}}', image_ref], timeout=30)
        named = (result.stdout or "").strip() if result.returncode == 0 else ""
        return named if named and named != "<no value>" else DEFAULT_RUNTIME

    @staticmethod
    def _seat_size(container: str) -> str:
        """The size class a seat container was minted at (its label); "" when unlabelled."""
        labels = ((_docker_inspect(container) or {}).get("Config") or {}).get("Labels") or {}
        return str(labels.get(SEAT_LABEL_SIZE) or "")

    @staticmethod
    def _seat_image_ref(container: str) -> str:
        """The pinned image a seat container was started with (its label); "" when unlabelled."""
        labels = ((_docker_inspect(container) or {}).get("Config") or {}).get("Labels") or {}
        return str(labels.get(SEAT_LABEL_IMAGE_REF) or "")

    # --- MCP server seats ---

    def _running_stream_link(self, container: str, seat_id: str) -> Optional[Dict[str, Any]]:
        """The link of an MCP server seat that already runs, read back from its own wake; None when it has none."""
        spec = _docker_inspect(container) or {}
        try:
            wake = json.loads(_container_env(spec).get(SEAT_WAKE_ENV) or "{}")
        except ValueError:
            return None
        resume = wake.get("resume") or {}
        secret = str(resume.get("link_secret") or "")
        if not secret or not resume.get("stream_link"):
            return None
        try:
            self._registry().touch(seat_id)
        except Exception as exc:
            logger.warning("docker_mcp_server_seat_touch_failed", seat_id=seat_id, error=str(exc),
                           error_type=type(exc).__name__)
        return {"success": True, "method": "docker_running", "container": container, "snapshot_id": "",
                "note": "already_running", "link": {"secret": secret}}

    def _drop_stream_link_reservation(self, seat_id: str) -> None:
        """An MCP server seat that never ran keeps no record and no lease."""
        try:
            self._registry().record_discard(seat_id)
        except Exception as exc:
            logger.error("docker_mcp_server_seat_reservation_kept", seat_id=seat_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)

    def _start_mcp_server_seat(self, start: SeatStart) -> Dict[str, Any]:
        """An MCP server seat: a container of the server's pinned image, booted once from its wake.

        The seat runtime (``motet.core.seat.entry``, role ``mcp_server``) is
        the seat runtime image's (``_resolve_mcp_seat_runtime_template``),
        packed into a read-only volume
        (``docker_seat_runtime``) and started through its own loader, so it
        runs whatever libc the image has; on a checkout-mounted stack the
        checkout's ``SEAT_APP_MEMBERS`` are bound over the volume's app. A
        remote server's version has no image: its seat runs the bridge in a
        container of the seat runtime image, on that image's own Python. The wake
        (``MOTET_SEAT_WAKE``) carries the seat's identity, its link secret,
        its stream link (the gateway address under the seat's own lease)
        and the image's config; the runtime starts the server as the image's
        non-root user (else uid 10001), which cannot read it.

        A seat that runs is found as it is (several workers share it). Any
        other start is cold: there is no snapshot, so an earlier container
        of the seat is removed and the next ``spawn`` starts the server. The
        container has no Docker socket, no capability but ``MCP_SERVER_CAPS``,
        no new privileges, a read-only root with a tmpfs ``/tmp``, its size
        class's memory, CPUs and processes, and no restart policy (the next
        call starts a seat that died). It is on the network the Valkey
        gateway is on; its release discards it.
        """
        import secrets

        from motet.core.distributed.seats.docker_seat_runtime import RUNTIME_MOUNT, ensure_seat_runtime
        from motet.core.mcp.remote_servers import is_seat_marker

        seat_id, tenant = start.seat_id.strip(), normalize_tenant_id(start.tenant_id)
        service_id = str(start.option("service_id") or "")
        disk = str(start.option("bundle_disk") or "")
        exec_image = str(start.option("exec_image") or "")
        remote = is_seat_marker(disk)
        if not (seat_id and tenant and service_id):
            return {"success": False, "error": "an MCP server seat start needs a seat id, tenant id and service id"}
        if not remote and not exec_image:
            return {"success": False, "error": f"MCP server seat {seat_id} for {service_id}: the start names no pinned image"}
        size_class = str(start.option("size_class") or MCP_SERVER_DEFAULT_CLASS)
        size = SIZE_CLASSES.get(size_class)
        if size is None:
            return {"success": False, "error": f"MCP server seat {seat_id}: no size class {size_class!r}"}
        template = _resolve_mcp_seat_runtime_template()
        spec = _docker_inspect(template) if template else None
        if not spec:
            return {"success": False, "error": (
                f"MCP server seat {seat_id}: no container to take the seat runtime from; start the "
                f"Compose service {MCP_SEAT_RUNTIME_SERVICES[0]!r}, or set {MCP_SEAT_RUNTIME_TEMPLATE_ENV}")}
        runtime_image = str((spec.get("Config") or {}).get("Image") or "").strip()
        host_config = spec.get("HostConfig") or {}
        binds = host_config.get("Binds")
        t0 = time.monotonic()
        try:
            if remote:
                image, entrypoint = runtime_image, "python"
                entry_args = ["-u", "-m", "motet.core.seat.entry"]
                app = "/app"
                runtime_args = ["-e", "PYTHONPATH=/app:/app/motet-sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1"]
            else:
                runtime = ensure_seat_runtime(runtime_image, project=_compose_project(), run=_run_docker_cli)
                image, entrypoint, entry_args = exec_image, runtime.loader_path, runtime.entry_args()
                app = f"{RUNTIME_MOUNT}/app"
                runtime_args = ["-v", runtime.mount_arg(), *runtime.env_args()]
            image_config = _image_config(image)
            app_mounts = checkout_app_mounts(binds, app)
        except (RuntimeError, ValueError) as exc:
            logger.error("docker_mcp_server_seat_prepare_failed", seat_id=seat_id, tenant_id=tenant,
                         service_id=service_id, error=str(exc))
            return {"success": False, "error": f"MCP server seat {seat_id} for {service_id}: {exc}"}
        container = f"motet-seat-{seat_id}"
        existing = self._get_seat_container(seat_id)
        if existing and self._is_container_running(existing):
            # Several workers share the seat: a second worker's ensure finds it as it is.
            running = self._running_stream_link(existing, seat_id)
            if running is not None:
                return running
        if existing:
            # No snapshot to come back to: a start is a new life on a new secret.
            error = self._remove_containers(existing, seat_id=seat_id)
            if error:
                return {"success": False, "error": f"MCP server seat {seat_id} for {service_id}: {error}"}
        secret = secrets.token_urlsafe(24)
        # The seat reaches Valkey through the gateway as itself: a lease the gateway alone accepts,
        # on the network the gateway is on.
        try:
            registry = self._registry()
            registry.reserve(seat_id, role=MCP_SERVER.name, tenant_id=tenant,
                             host_id=self._registry_host(registry).host_id,
                             fields={"container": container, **mcp_server_record_fields(start, disk)})
            lease = registry.issue_lease(seat_id)
        except Exception as exc:
            logger.error("docker_mcp_server_seat_lease_failed", seat_id=seat_id, tenant_id=tenant,
                         service_id=service_id, error=str(exc), error_type=type(exc).__name__, exc_info=True)
            return {"success": False, "error": f"MCP server seat {seat_id} for {service_id}: no lease ({exc})"}
        gateway_url = _gateway_identity(f"MOTET_REDIS_URL={docker_seat_gateway_url()}", seat_id, lease).split("=", 1)[1]
        wake = {
            "identity": {"seat_id": seat_id, "role": MCP_SERVER.name},
            "resume": {
                "seat_id": seat_id, "link_secret": secret, "service_id": service_id,
                "instance_key": str(start.option("instance_key") or ""),
                "bundle": disk, "exec_root": "image", "image_config": image_config, "unix_time": time.time(),
                "stream_link": {"redis_url": gateway_url, "tenant_id": tenant},
            },
        }
        network = (os.environ.get(VALKEY_NETWORK_ENV) or VALKEY_NETWORK_DEFAULT).strip()
        args: List[str] = [
            "docker", "run", "-d", "--init", "--name", container,
            *_seat_label_args(seat_id, MCP_SERVER.name, tenant, {SEAT_LABEL_IMAGE_REF: exec_image or image}),
            *_blank_compose_label_args(),
            "--network", network,
            "--cap-drop", "ALL", *(arg for cap in MCP_SERVER_CAPS for arg in ("--cap-add", cap)),
            "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", MCP_SERVER_TMPFS,
            *_size_limits(size),
            *runtime_args, *app_mounts,
            *_seat_log_args(binds, seat_id, tenant, MCP_SERVER.name),
            "-e", f"{SEAT_WAKE_ENV}={json.dumps(wake, separators=(',', ':'))}",
            "--entrypoint", entrypoint,
            *_extra_host_args(host_config),
            image, *entry_args,
        ]
        result = _run_docker_cli(args, timeout=120)
        if result.returncode != 0:
            # Never log the arguments: the wake holds the link secret.
            error = _cli_error(result, "docker run")
            logger.error("docker_mcp_server_seat_run_failed", seat_id=seat_id, tenant_id=tenant,
                         service_id=service_id, error=error[-300:])
            self._drop_stream_link_reservation(seat_id)
            return {"success": False, "error": f"MCP server seat {seat_id} for {service_id}: {error[-300:]}"}
        not_serving = self._wait_workspace_link(container, timeout_s=MCP_SERVER_READY_TIMEOUT_S,
                                                marker=MCP_SERVER_SERVING_MARKER)
        if not_serving:
            logger.error("docker_mcp_server_seat_not_serving", seat_id=seat_id, tenant_id=tenant,
                         service_id=service_id, error=not_serving)
            self._remove_containers(container, seat_id=seat_id)
            self._drop_stream_link_reservation(seat_id)
            return {"success": False, "error": f"MCP server seat {seat_id} for {service_id}: {not_serving}"}
        # The link is this life's secret alone: the seat is reached on its streams and listens on no port.
        link: Dict[str, Any] = {"secret": secret}
        outcome: Dict[str, Any] = {
            "success": True, "method": "docker_run", "container": container, "snapshot_id": "", "link": link,
            "wake_seconds": round(time.monotonic() - t0, 3),
            # On the record: the class and memory the container is limited to, which metering and the seat budget read.
            "size_class": size.name, "mem_mib": size.mem_mib,
        }
        logger.info("docker_mcp_server_seat_started", seat_id=seat_id, tenant_id=tenant, service_id=service_id,
                    container=container, image=exec_image or image, remote=remote, size_class=size.name,
                    wake_seconds=outcome["wake_seconds"])
        self._registry_start(
            seat_id, outcome, role=MCP_SERVER.name, tenant_id=tenant,
            # No seat owns it: the workers that call it share it.
            service_id=service_id,
            instance_key=str(start.option("instance_key") or ""),
            fields={"container": container, **mcp_server_record_fields(start, disk)},
        )
        return outcome

    # --- workspace seats ---

    def _ensure_workspace_network(self, name: str) -> Optional[str]:
        """The workspaces bridge: links reachable by the workers on it, the platform services not."""
        if _run_docker_cli(["docker", "network", "inspect", name], timeout=15).returncode == 0:
            return None
        result = _run_docker_cli(["docker", "network", "create", "--driver", "bridge", name], timeout=30)
        if result.returncode != 0:
            return _cli_error(result, "docker network create")
        logger.info("docker_workspace_network_created", network=name)
        return None

    def _wait_workspace_link(self, container: str, timeout_s: Optional[float] = None,
                             marker: str = "WORKSPACE_SERVING") -> Optional[str]:
        """The seat prints ``marker`` when it serves (a workspace ``WORKSPACE_SERVING`` and its gate ``WORKSPACE_GATE_SERVING`` once they listen, an MCP server seat ``MCP_SERVER_SERVING`` once it reads its stream link); a container that exits first is an error.

        Only the current start's output counts: ``docker logs`` keeps every
        earlier run's, so a woken seat's log already holds the line its last
        run printed. The wait reads from the container's ``StartedAt`` (the
        daemon's clock, as the log timestamps are).
        """
        import time

        from motet.core.workers.concurrency_primitives import worker_sleep

        started_at = str((((_docker_inspect(container) or {}).get("State")) or {}).get("StartedAt") or "")
        if not started_at:
            return f"seat container {container!r} has no start time to read its link's output from"
        timeout_s = WORKSPACE_READY_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + timeout_s
        while True:
            logs = _run_docker_cli(["docker", "logs", "--since", started_at, "--tail", "50", container], timeout=15)
            text = (logs.stdout or "") + (logs.stderr or "")
            if marker in text:
                return None
            if self._is_container_running(container) is False:
                return f"seat link exited before serving: {text.strip()[-300:]}"
            if time.monotonic() > deadline:
                return f"seat link did not serve within {timeout_s:.0f}s"
            worker_sleep(0.2)

    def _workspace_link(self, container: str, spec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Where the owner connects: the container on the bridge, or a gated workspace's gate, which relays to it.

        The secret is the listener's own: the container's, or the gate's
        (a gated workspace's container holds none). Every link names the
        proof: a container given other link files is re-minted at its ensure.
        """
        labels = ((spec or {}).get("Config") or {}).get("Labels") or {}
        gated = labels.get(SEAT_LABEL_NETWORK, "open") != "open"
        listener = f"{container}{WORKSPACE_GATE_SUFFIX}" if gated else container
        listener_spec = (_docker_inspect(listener) or {}) if gated else (spec or {})
        return {"host": listener, "port": SEAT_LINK_PORT, "proof": LINK_PROOF,
                "secret": _container_env(listener_spec).get("MOTET_WORKSPACE_LINK_SECRET", "")}

    def _start_workspace_pair(self, container: str) -> Optional[str]:
        """``docker start`` a workspace (its gate first, when it has one) and wait for each to serve; the error, or None."""
        gate = self._paired_container(container)
        for name, marker in (((gate, "WORKSPACE_GATE_SERVING"),) if gate else ()) + ((container, "WORKSPACE_SERVING"),):
            if self._is_container_running(name):
                continue
            started = _run_docker_cli(["docker", "start", name], timeout=60)
            if started.returncode != 0:
                return _cli_error(started, f"docker start {name}")
            error = self._wait_workspace_link(name, marker=marker)
            if error:
                return error
        return None

    def _create_workspace_gate(self, container: str, *, seat_id: str, tenant: str, image: str,
                               policy: Dict[str, Any], secret: str) -> Optional[str]:
        """Create (not start) a gated workspace's gate: the same image on the bridge, the shared volume, the policy.

        It holds the link's secret too: a request's credentialed upstreams
        and a person's credentials reach its proxy only from a header that
        carries it.
        """
        name = f"{container}{WORKSPACE_GATE_SUFFIX}"
        template = _resolve_seat_template(WORKER_ROLE)
        binds = (((_docker_inspect(template) or {}).get("HostConfig") or {}).get("Binds")) if template else None
        args: List[str] = [
            "docker", "create", "--init", "--name", name, "--network", workspace_network(),
            *_label_args({SEAT_LABEL_GATE: seat_id, SEAT_LABEL_TENANT: tenant}), *_stack_labels(),
            *WORKSPACE_GATE_LIMITS, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "-v", f"{self._run_volume(seat_id)}:{NET_DIR}", "--restart", "unless-stopped",
            "-e", f"{NETWORK_ENV}={json.dumps(policy)}", "-e", f"MOTET_WORKSPACE_LINK_SECRET={secret}",
            *_seat_log_args(binds, seat_id, tenant, WORKSPACE_ROLE),
            image, "python3", f"{WORKSPACE_LINK_DIR}/_workspace_gate.py",
        ]
        created = _run_docker_cli(args, timeout=300)
        if created.returncode != 0:
            return _cli_error(created, "docker create of the gate")
        copied = _place_workspace_link(name)
        if copied.returncode != 0:
            return f"could not place the gate's files: {_cli_error(copied, 'docker cp')}"
        return None

    def _workspace_lock(self, seat_id: str) -> Any:
        """One lock per workspace seat: concurrent ensures of one workspace take turns."""
        from motet.core.workers.concurrency_primitives import WorkerLock

        guard = self.__dict__.setdefault("_workspace_locks_guard", WorkerLock())
        with guard:
            locks = self.__dict__.setdefault("_workspace_locks", {})
            lock = locks.get(seat_id)
            if lock is None:
                lock = locks[seat_id] = WorkerLock()
            return lock

    # A workspace's first calls may arrive side by side: the second could
    # ``docker start`` a container the first was still creating (before its
    # link file was copied in), see it exit, and remove it, failing both.
    # Every workspace ensure runs on the platform worker, so one
    # process-level lock per seat (``_workspace_lock``, taken in
    # ``start_seat``) serializes them; the second finds the first's container running.

    def _start_workspace_seat(self, seat_id: str, *, tenant_id: str, options: Mapping[str, Any]) -> Dict[str, Any]:
        """Mint or wake the workspace seat for one workspace tuple: a container from the bundle exec image with its volume.

        The container is the sandbox (bubblewrap cannot run in one), the
        named volume ``volume_id`` is ``/scratch`` and outlives stops and
        re-mints, the workspace link is the container's process and the
        answer's ``link`` is where the owning worker connects. A stopped
        seat wakes with ``docker start``; one minted from an image that is
        no longer the pinned one is re-minted (its volume stays).

        A skill whose install allows ``none`` or some hosts (``options``
        ``network``) gets a gated workspace: the container on ``--network
        none`` with its gate beside it on the bridge (``_create_workspace_gate``),
        sharing ``NET_DIR``; the link is the gate's. A workspace
        minted with another policy is re-minted, its volume kept.
        """
        import secrets

        seat = (seat_id or "").strip()
        tenant = normalize_tenant_id(tenant_id)
        image_stack, volume_id = str(options.get("image_stack") or ""), str(options.get("volume_id") or "")
        owner_seat_id, workspace_key = str(options.get("owner_seat_id") or ""), str(options.get("workspace_key") or "")
        bundle_id = str(options.get("bundle_id") or "")
        if not seat or not tenant or not volume_id:
            return {"success": False, "error": "a workspace seat start needs a seat id, tenant id and volume id"}
        image = str(options.get("oci_image_ref") or "").strip()
        if not image:
            from motet.core.execution.image_stacks import resolve_image_stack

            stack = resolve_image_stack(image_stack)
            image = stack.oci_image_ref if stack is not None else ""
        if not image:
            return {"success": False, "error": f"no exec image for workspace {seat!r}: image stack {image_stack!r} is not pinned and no ref was given"}
        fields = {**workspace_record_fields(options), "image": image}

        def _done(outcome: Dict[str, Any]) -> Dict[str, Any]:
            container = str(outcome.get("container") or "")
            self._registry_start(
                seat, outcome, role=WORKSPACE_ROLE, tenant_id=tenant, owner=owner_seat_id, service_id=image_stack,
                instance_key=workspace_key, fields={**fields, **({"container": container} if container else {})},
            )
            return outcome

        reminted = ""
        size = workspace_size(options)
        size_label = _workspace_size_label(size)
        link_digest = _workspace_link_digest()
        gated = gated_network(options)
        network_label = _network_label(gated)
        existing = self._get_seat_container(seat)
        if existing:
            spec = _docker_inspect(existing)
            labels = ((spec or {}).get("Config") or {}).get("Labels") or {}
            minted_link = labels.get(SEAT_LABEL_LINK_DIGEST) or ""
            minted_size = labels.get(SEAT_LABEL_SIZE) or ""
            minted_network = labels.get(SEAT_LABEL_NETWORK) or "open"
            if minted_link != link_digest:
                # Its link server predates this side's (a request it does not know); the volume stays.
                logger.info("docker_workspace_seat_link_changed_reminting", seat_id=seat, container=existing,
                            minted_link=minted_link, link=link_digest)
                self._remove_containers(existing, seat_id=seat)
                existing, reminted = "", "link_changed"
            elif minted_size != size_label:
                # Minted at another size: limits are set at create; the volume stays.
                logger.info("docker_workspace_seat_size_changed_reminting", seat_id=seat, container=existing,
                            minted_size=minted_size, size=size_label)
                self._remove_containers(existing, seat_id=seat)
                existing, reminted = "", "size_changed"
            elif minted_network != network_label:
                # Minted for another network policy (a new version of the skill): the volume stays.
                logger.info("docker_workspace_seat_network_changed_reminting", seat_id=seat, container=existing,
                            minted_network=minted_network, network=network_label)
                self._remove_containers(existing, seat_id=seat)
                existing, reminted = "", "network_changed"
        if existing:
            if self._is_container_running(existing) and (not gated or self._start_workspace_pair(existing) is None):
                return _done({
                    "success": True, "method": "docker_running", "container": existing, "shelf": WORKSPACE.shelf,
                    "note": "already_running", "link": self._workspace_link(existing, spec),
                    "volume_id": volume_id, "bundle": image,
                })
            minted_from = ((spec or {}).get("Config") or {}).get("Labels", {}).get(SEAT_LABEL_IMAGE_REF) or ""
            if minted_from and minted_from != image:
                logger.info("docker_workspace_seat_stale_reminting", seat_id=seat, container=existing, minted_from=minted_from, image=image)
                self._remove_containers(existing, seat_id=seat)
                reminted = "stale_image"
            else:
                error = self._start_workspace_pair(existing)
                if error is None:
                    logger.info("docker_workspace_seat_resumed", seat_id=seat, tenant_id=tenant, container=existing)
                    return _done({
                        "success": True, "method": "docker_start", "container": existing, "shelf": WORKSPACE.shelf,
                        "resumed": True, "link": self._workspace_link(existing, spec),
                        "volume_id": volume_id, "bundle": image,
                    })
                logger.warning("docker_workspace_seat_resume_failed_reminting", seat_id=seat, container=existing, error=error)
                self._remove_containers(existing, seat_id=seat)
                reminted = "start_failed"

        network = workspace_network()
        error = self._ensure_workspace_network(network)
        if error:
            return {"success": False, "error": error}
        error, soft_limit = self._create_workspace_volume(volume_id, tenant, size.volume_bytes)
        if error:
            return {"success": False, "error": error}
        secret = secrets.token_urlsafe(24)
        container_name = f"motet-seat-{seat}"
        args: List[str] = [
            # --init: a reaper as PID 1, so what the workspace's calls leave behind does not pile up as zombies.
            "docker", "create", "--init", "--name", container_name, "--network", "none" if gated else network,
            *_seat_label_args(seat, WORKSPACE_ROLE, tenant, {
                SEAT_LABEL_VOLUME: volume_id, SEAT_LABEL_IMAGE_REF: image, SEAT_LABEL_LINK_DIGEST: link_digest,
                SEAT_LABEL_SIZE: size_label, SEAT_LABEL_NETWORK: network_label}),
            *_workspace_limits(size),
            # No raw sockets: the bridge carries the workers' and the platform worker's links, so the workspace's
            # code may not forge frames or ARP on it (ping still works through Docker's ICMP sockets).
            "--cap-drop", "NET_RAW",
            "-v", f"{volume_id}:/scratch", "-w", "/scratch", "--restart", "unless-stopped",
            "-e", f"MOTET_TENANT_ID={tenant}", "-e", f"MOTET_BUNDLE_ID={bundle_id}",
        ]
        if not gated:
            # The link's key: a gated workspace's is its gate's alone (only the gate reaches its link socket).
            args += ["-e", f"MOTET_WORKSPACE_LINK_SECRET={secret}"]
        if gated:
            # No network of its own: its link is a socket the gate relays to, its HTTP(S) the gate's proxy.
            args += ["-v", f"{self._run_volume(seat)}:{NET_DIR}", "-e", f"{GATED_ENV}=1",
                     "-e", f"{NETWORK_ENV}={json.dumps(gated)}"]
        if soft_limit:
            args += ["-e", f"{SCRATCH_LIMIT_ENV}={soft_limit}"]
        args += [image, "python3", f"{WORKSPACE_LINK_DIR}/_workspace_server.py"]
        created = _run_docker_cli(args, timeout=300)  # a first mint pulls the image
        if created.returncode != 0:
            error = _cli_error(created, "docker create")
            logger.error("docker_workspace_seat_mint_failed", seat_id=seat, tenant_id=tenant, image=image, error=error)
            return {"success": False, "error": error}
        # The link server, the link layer and the command runner go in before the first start:
        # the bundle image has no motet package.
        copied = _place_workspace_link(container_name)
        if copied.returncode != 0:
            self._remove_containers(container_name, seat_id=seat)
            return {"success": False, "error": f"could not place the workspace link in the seat: {_cli_error(copied, 'docker cp')}"}
        error = (self._create_workspace_gate(container_name, seat_id=seat, tenant=tenant, image=image, policy=gated,
                                             secret=secret)
                 if gated else None) or self._start_workspace_pair(container_name)
        if error:
            self._remove_containers(container_name, seat_id=seat)
            return {"success": False, "error": error}
        logger.info("docker_workspace_seat_minted", seat_id=seat, tenant_id=tenant, image=image, volume_id=volume_id,
                    container=container_name, network=network_label if gated else network, size=size_label,
                    disk="soft" if soft_limit else "quota")
        outcome: Dict[str, Any] = {
            "success": True, "method": "docker_run", "container": container_name, "shelf": WORKSPACE.shelf,
            "link": {"host": f"{container_name}{WORKSPACE_GATE_SUFFIX}" if gated else container_name,
                     "port": SEAT_LINK_PORT, "secret": secret, "proof": LINK_PROOF},
            "volume_id": volume_id, "bundle": image,
        }
        if reminted:
            outcome["reminted"] = reminted
        return _done(outcome)

    def _volume_quota(self) -> bool:
        """Whether the local volume driver enforces a size (``--opt size``: xfs with project quotas); asked once.

        The probe makes and removes a volume of its own: asking for a size
        on a volume that already exists answers success and sets nothing.
        """
        known = self.__dict__.get("_volume_quota_known")
        if known is not None:
            return bool(known)
        import secrets

        probe = f"motet-quota-probe-{secrets.token_hex(4)}"
        made = _run_docker_cli(["docker", "volume", "create", "--opt", "size=64m", probe], timeout=30)
        error = _cli_error(made, "docker volume create")
        if made.returncode == 0:
            _remove_volume(probe)
        elif NO_VOLUME_QUOTA not in error:
            raise RuntimeError(f"cannot tell whether workspace volumes take a quota: {error}")
        supported = made.returncode == 0
        logger.info("docker_workspace_volume_quota", supported=supported)
        self.__dict__["_volume_quota_known"] = supported
        return supported

    def _create_workspace_volume(self, volume_id: str, tenant: str, size_bytes: int) -> Tuple[str, int]:
        """Create (or keep) a workspace's named volume; an error, and the soft disk limit (0 when the volume has a quota).

        Where the driver enforces a size (``_volume_quota``) the volume is
        made with a quota of ``size_bytes``; otherwise it is made without
        one and the link server checks ``/scratch`` against ``size_bytes``
        (``DiskGuard``). A quota is set when the volume is made: an existing
        volume keeps what it was made with.
        """
        try:
            quota = self._volume_quota()
        except RuntimeError as exc:
            return str(exc), 0
        held = _other_stack(_volume_inspect(volume_id))
        if held:
            return f"volume {volume_id!r} belongs to stack {held!r} on this Docker daemon", 0
        args = ["docker", "volume", "create", "--label", f"{SEAT_LABEL_TENANT}={tenant}", *_stack_labels()]
        if quota:
            args += ["--opt", f"size={size_bytes}"]
        made = _run_docker_cli([*args, volume_id], timeout=30)
        if made.returncode != 0:
            return _cli_error(made, "docker volume create"), 0
        return "", 0 if quota else size_bytes


__all__ = ["DockerSeatBackend"]
