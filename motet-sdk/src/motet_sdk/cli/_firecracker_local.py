"""
Motet SDK - Local Firecracker Worker Backend Helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Preflight and environment setup so lima / Firecracker local mode
    points the lifecycle worker at a Firecracker host agent the same
    way a KVM deploy does. On a Mac, Compose runs inside the Lima VM
    (same host as the seats). On a Linux KVM box, Compose stays on
    this machine. ``local down`` stops running seats (not hibernate)
    when the agent answers /healthz, then compose down.

Dependencies:
    - stdlib urllib for the agent health probe and lifecycle POSTs
    - subprocess / shutil for limactl and /dev/kvm checks

Usage:
    from motet_sdk.cli._firecracker_local import apply_worker_backend
    apply_worker_backend("firecracker")
    cleanup_firecracker_seats()

Notes:
    - Docker Desktop cannot run Firecracker. The agent must be on Linux
      with KVM (Lima ``pandastack-lima-vm`` locally, or the same host).
    - ``motet local mode lima`` (or ``--worker-backend firecracker``)
      runs Compose in the Lima VM so guests and Valkey share one Linux
      network. Native ``/dev/kvm`` keeps Compose on this host.
    - The lifecycle worker reaches the agent at
      MOTET_LIFECYCLE_FC_BASE_URL (default host.docker.internal:9400).
      The CLI probes MOTET_FC_HOST_PROBE_URL (default 127.0.0.1:9400)
      and falls back to curl inside Lima when that forward is missing.
    - /healthz reports ``vault_mode``, ``vault_resolve_url``, ``vault_key``
      and ``env_secrets`` (booleans and names only). Seats get model
      provider keys from the API over the resolve URL, so the keys belong
      in the Compose stack's ``MOTET_<PROVIDER>_API_KEY`` settings, not the
      agent's environment. Lima / firecracker
      up refuses an agent whose seats could not read the vault: a lease
      mode agent (the default) without a resolve URL, or a master_key
      mode agent without the key.
    - ``drop_offline_worker_rows`` removes roster rows of workers that are
      not listening (``local up`` and ``local recreate`` run it after the
      seat templates replace their old containers): the unprefixed rows of
      blank and platform workers in the platform Valkey (``redis``), and each
      tenant's ``{tenant}:worker:*`` rows in that tenant's own Valkey, for
      every tenant in ``motet:tenant:index``. The tenant rows are read in the
      ``platform`` container, whose Valkey client routes each key to its
      tenant's Valkey.
    - ``live_platform_members`` reads the platform role record
      (``motet:platform:members`` rows written in the last minute) through
      ``redis-cli`` in the Compose Valkey service; ``local status`` and
      ``local doctor`` report the platform from it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence

import click

WORKER_BACKENDS = ("docker", "firecracker")
LOCAL_MODES = ("docker", "lima")
DEFAULT_FC_COMPOSE_URL = "http://host.docker.internal:9400"
DEFAULT_FC_PROBE_URL = "http://127.0.0.1:9400"
DEFAULT_LIMA_INSTANCE = "pandastack-lima-vm"
DEFAULT_LIMA_MOTET_ROOT = "/motet"
# Compose ``motet_dev`` bridge gateway (docker-compose.distributed.yml).
# Firecracker guests reach published Compose ports via this host IP.
DEFAULT_LIMA_COMPOSE_HOST = "172.28.0.1"
_LIMA_COMPOSE_ENV = (
    "MOTET_IMAGE_REGISTRY",
    "MOTET_IMAGE_TAG",
    "MOTET_LIFECYCLE_BACKEND",
    "MOTET_LIFECYCLE_FC_BASE_URL",
    "MOTET_LIFECYCLE_FC_TIMEOUT",
    "MOTET_LIFECYCLE_FC_TOKEN",
)
# The platform role: its members' roster rows carry this tenant, and each
# member writes a status row (with its worker id) into the members hash.
PLATFORM_TENANT = "platform"
PLATFORM_MEMBERS_KEY = "motet:platform:members"
# A member whose status row is older than this is not serving (the runtime's
# MEMBER_ROW_MAX_AGE_S in motet.core.workers.platform_member).
PLATFORM_MEMBER_ROW_MAX_AGE_S = 60.0
REDIS_SERVICE = "redis"
# Where a tenant's keys are reached: the platform service's Valkey client routes each to its tenant's Valkey.
PLATFORM_SERVICE = "platform"
# One Valkey command through that client, printed the way redis-cli prints it (one item per line).
_ROUTED_COMMAND = (
    "import sys\n"
    "from motet.core.distributed.redis_manager import get_sync_redis_client\n"
    "reply = get_sync_redis_client().execute_command(*sys.argv[1:])\n"
    "for item in (reply if isinstance(reply, (list, set, tuple)) else [reply]):\n"
    "    print(item.decode() if isinstance(item, bytes) else item)\n"
)
TENANT_INDEX_KEY = "motet:tenant:index"
REDIS_DB = "1"
# The words the runtime's env flags accept (motet.core.utils.env); the SDK
# cannot import the runtime.
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _env_flag(name: str) -> Optional[bool]:
    """True or False for a truthy or falsy word (trimmed, any case); None when unset, blank or unrecognised."""
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return None


def apply_worker_backend(
    backend: str,
    *,
    probe_health: Optional[Callable[[str], bool]] = None,
) -> None:
    """Set lifecycle env for compose, or preflight the Firecracker agent."""
    name = (backend or "docker").strip().lower()
    if name == "docker":
        os.environ["MOTET_LIFECYCLE_BACKEND"] = "docker"
        return
    if name != "firecracker":
        raise click.ClickException(
            f"Unknown worker backend {backend!r}. Use docker or firecracker."
        )
    _prepare_firecracker(probe_health=probe_health or agent_is_healthy)


def agent_is_healthy(probe_url: str) -> bool:
    """True when GET {probe_url}/healthz returns HTTP 2xx."""
    return fetch_agent_health(probe_url) is not None


def fetch_agent_health(probe_url: str) -> Optional[Dict[str, Any]]:
    """Parsed /healthz body, or None when the agent is unreachable."""
    payload = _http_json("GET", probe_url.rstrip("/") + "/healthz", timeout=2.0)
    if payload is not None:
        return payload
    if compose_in_lima():
        return _lima_http_json("GET", "/healthz", timeout=5.0)
    return None


def agent_token() -> str:
    """Bearer token for the host agent (its MOTET_FC_HOST_TOKEN)."""
    return (
        os.environ.get("MOTET_LIFECYCLE_FC_TOKEN", "").strip()
        or os.environ.get("MOTET_FC_HOST_TOKEN", "").strip()
    )


def compose_fc_base_url() -> str:
    return (
        os.environ.get("MOTET_LIFECYCLE_FC_BASE_URL", "").strip()
        or DEFAULT_FC_COMPOSE_URL
    )


def probe_fc_url() -> str:
    return (
        os.environ.get("MOTET_FC_HOST_PROBE_URL", "").strip() or DEFAULT_FC_PROBE_URL
    )


def lima_instance_name() -> str:
    return os.environ.get("MOTET_FC_LIMA", "").strip() or DEFAULT_LIMA_INSTANCE


def lima_motet_root() -> str:
    return os.environ.get("MOTET_FC_LIMA_MOTET", "").strip() or DEFAULT_LIMA_MOTET_ROOT


def resolved_local_mode() -> str:
    """Sticky CLI mode: ``docker`` (this machine) or ``lima`` (Compose in the VM)."""
    from motet_sdk.cli._config import get_cli_config

    raw = os.environ.get("MOTET_LOCAL_MODE") or get_cli_config().get("local_mode") or "docker"
    name = str(raw).strip().lower()
    return name if name in LOCAL_MODES else "docker"


def backend_for_mode(mode: str) -> str:
    """Lifecycle backend for a persisted local mode."""
    return "firecracker" if str(mode).strip().lower() == "lima" else "docker"


def resolve_worker_backend(worker_backend: Optional[str]) -> str:
    """``--worker-backend`` override, else the persisted lima/docker mode."""
    if worker_backend:
        name = worker_backend.strip().lower()
        if name not in WORKER_BACKENDS:
            raise click.ClickException(
                f"Unknown worker backend {worker_backend!r}. Use docker or firecracker."
            )
        return name
    return backend_for_mode(resolved_local_mode())


def compose_in_lima(*, backend: Optional[str] = None) -> bool:
    """True when Compose should run inside the Lima VM.

    Mac + firecracker/lima: yes (seats and Valkey on one Linux host).
    Native ``/dev/kvm``: no (this machine already is the KVM host).
    ``MOTET_FC_COMPOSE_IN_LIMA=0|1`` overrides.
    """
    flag = _env_flag("MOTET_FC_COMPOSE_IN_LIMA")
    if flag is False:
        return False
    name = (backend or os.environ.get("MOTET_LIFECYCLE_BACKEND") or "").strip().lower()
    if not name:
        name = backend_for_mode(resolved_local_mode())
    if name != "firecracker":
        return False
    if flag is True:
        return True
    if os.path.exists("/dev/kvm"):
        return False
    return shutil.which("limactl") is not None


def lima_shell_prefix(*, env: Optional[Dict[str, str]] = None) -> List[str]:
    """``limactl shell --workdir /motet … -- env KEY=VAL`` prefix."""
    lima = shutil.which("limactl")
    if lima is None:
        raise click.ClickException(
            "limactl is not on PATH. Install Lima or set "
            "MOTET_FC_COMPOSE_IN_LIMA=0 to compose on this machine."
        )
    command = [
        lima,
        "shell",
        "--workdir",
        lima_motet_root(),
        lima_instance_name(),
        "--",
        "env",
    ]
    merged = dict(env or {})
    for key in _LIMA_COMPOSE_ENV:
        value = os.environ.get(key, "").strip()
        if value and key not in merged:
            merged[key] = value
    for key, value in merged.items():
        if value:
            command.append(f"{key}={value}")
    return command


def lima_compose_file() -> str:
    """Compose file path inside the Lima VM (repo mount)."""
    return f"{lima_motet_root()}/docker-compose.distributed.yml"


def ensure_lima_compose_ready() -> None:
    """Lima is up, has /dev/kvm, Docker Compose, and the Motet mount."""
    _require_lima_kvm()
    root = lima_motet_root()
    instance = lima_instance_name()
    lima = shutil.which("limactl")
    assert lima is not None
    probe = subprocess.run(
        [
            lima,
            "shell",
            "--workdir",
            root,
            instance,
            "--",
            "sh",
            "-lc",
            f"test -f {lima_compose_file()} && docker compose version",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        raise click.ClickException(
            f"Lima {instance} cannot run Compose at {root}. "
            "Install Docker Engine in the VM and mount this repo at "
            f"{root} (lima.yaml mounts).\n{detail}"
        )


def lima_compose_host() -> str:
    """Host IP Firecracker guests use for Compose-published ports.

    ``MOTET_FC_COMPOSE_HOST`` overrides the default Compose bridge gateway.
    """
    return os.environ.get("MOTET_FC_COMPOSE_HOST", "").strip() or DEFAULT_LIMA_COMPOSE_HOST


def guest_vault_resolve_url() -> str:
    """Where a lease-mode seat resolves vault reads: the API on the Compose host."""
    return f"http://{lima_compose_host()}:8000/api/v1/vault/resolve"


def _agent_vault_problem(health: Dict[str, Any]) -> Optional[str]:
    """Why woken seats could not read the vault, from the agent's /healthz (None when they can)."""
    restart = "  sudo -E motet-firecracker serve --host 0.0.0.0 --port 9400"
    mode = str(health.get("vault_mode") or "lease")
    if mode == "lease" and health.get("vault_resolve_url") is False:
        return (
            "Firecracker host agent is up in vault lease mode but has no resolve URL. "
            "Worker seats cannot read vault credentials.\n"
            "Restart the agent with:\n"
            f"  export MOTET_FC_GUEST_VAULT_RESOLVE_URL={guest_vault_resolve_url()}\n" + restart
        )
    if mode == "master_key" and health.get("vault_key") is False:
        return (
            "Firecracker host agent is up in master_key vault mode but has no vault master key "
            "for wake payloads. Worker seats cannot decrypt vault credentials.\n"
            "Restart the agent with the key Compose uses in MOTET_FC_GUEST_VAULT_MASTER_KEY, "
            "or drop MOTET_FC_GUEST_VAULT_MODE for lease mode:\n" + restart
        )
    return None


def print_lima_compose_notes() -> None:
    """Remind operators that the browser and guest URLs are now Lima-local."""
    host = lima_compose_host()
    click.echo(
        "Compose is running inside Lima. Forward Lima :8000 to the Mac "
        "(lima.yaml portForwards) so Chat Explorer is http://127.0.0.1:8000. "
        "Point motet-firecracker MOTET_FC_GUEST_* URLs at the Compose "
        "bridge on this VM (not the Mac), e.g. "
        f"MOTET_FC_GUEST_REDIS_URL=rediss://{host}:6380/1 "
        f"MOTET_FC_GUEST_EMBEDDING_ENDPOINT=http://{host}:8091 "
        f"MOTET_FC_GUEST_REDIS_GATEWAY_URL=redis://{host}:6390/1 "
        f"(override host with MOTET_FC_COMPOSE_HOST); then restart the agent."
    )


def _prepare_firecracker(*, probe_health: Callable[[str], bool]) -> None:
    probe = probe_fc_url()
    if not probe_health(probe):
        _require_lima_kvm()
        raise click.ClickException(
            "Firecracker host agent is not reachable at "
            f"{probe.rstrip('/')}/healthz"
            + (" (or inside Lima :9400)" if compose_in_lima() else "")
            + ".\n"
            "Start it on the KVM host (Lima locally):\n"
            f"  export MOTET_FC_GUEST_VAULT_RESOLVE_URL={guest_vault_resolve_url()}\n"
            "  export MOTET_FC_HOST_TOKEN=$(openssl rand -hex 24)   # LCM sends it as MOTET_LIFECYCLE_FC_TOKEN\n"
            "  sudo -E motet-firecracker serve --host 0.0.0.0 --port 9400\n"
            "Compose runs in the Lima VM; LCM uses "
            f"{compose_fc_base_url()}. "
            "Guest disks and goldens (once per image): sudo motet-firecracker provision"
        )
    if probe_health is agent_is_healthy:
        health = fetch_agent_health(probe) or {}
        vault_problem = _agent_vault_problem(health)
        if vault_problem:
            raise click.ClickException(vault_problem)
    os.environ["MOTET_LIFECYCLE_BACKEND"] = "firecracker"
    os.environ.setdefault("MOTET_LIFECYCLE_FC_BASE_URL", compose_fc_base_url())
    os.environ.setdefault("MOTET_LIFECYCLE_FC_TIMEOUT", "300")
    if agent_token():
        os.environ.setdefault("MOTET_LIFECYCLE_FC_TOKEN", agent_token())
    if compose_in_lima():
        ensure_lima_compose_ready()
        click.echo(
            "Worker lifecycle backend: firecracker "
            f"({os.environ['MOTET_LIFECYCLE_FC_BASE_URL']}); "
            f"Compose in Lima {lima_instance_name()} ({lima_motet_root()})"
        )
    else:
        click.echo(
            "Worker lifecycle backend: firecracker "
            f"({os.environ['MOTET_LIFECYCLE_FC_BASE_URL']})"
        )


def _require_lima_kvm() -> None:
    """Fail with a Lima/KVM hint when the agent is down on a Mac-style lab."""
    if _env_flag("MOTET_FC_SKIP_LIMA_CHECK"):
        return
    lima = shutil.which("limactl")
    if lima is None:
        if os.path.exists("/dev/kvm"):
            return
        raise click.ClickException(
            "Firecracker local mode needs Linux KVM or Lima "
            f"({DEFAULT_LIMA_INSTANCE}). limactl is not on PATH and "
            "/dev/kvm is missing (Docker Desktop cannot run Firecracker)."
        )
    instance = lima_instance_name()
    listed = subprocess.run(
        [lima, "list", "-q"],
        capture_output=True,
        text=True,
        check=False,
    )
    names = {line.strip() for line in (listed.stdout or "").splitlines() if line.strip()}
    if listed.returncode != 0 or instance not in names:
        raise click.ClickException(
            f"Lima VM {instance} is not listed. Start it "
            f"(`limactl start {instance}`) with nestedVirtualization "
            "and /dev/kvm, then start motet-firecracker inside the guest."
        )
    kvm = subprocess.run(
        [lima, "shell", instance, "--", "test", "-c", "/dev/kvm"],
        capture_output=True,
        text=True,
        check=False,
    )
    if kvm.returncode != 0:
        raise click.ClickException(
            f"Lima VM {instance} has no /dev/kvm. Enable "
            "nestedVirtualization in lima.yaml and restart the instance."
        )


def _http_json(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    timeout: float,
) -> Optional[Dict[str, Any]]:
    """GET/POST JSON; None when the URL is unreachable."""
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if agent_token():
        headers["Authorization"] = f"Bearer {agent_token()}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            if not (200 <= int(resp.status) < 300):
                return None
            raw = resp.read().decode()
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        ValueError,
    ):
        return None
    if not raw.strip():
        return {"status": "ok"} if method == "GET" else {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else {"status": "ok"}


def _lima_http_json(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    timeout: float,
) -> Optional[Dict[str, Any]]:
    """GET/POST JSON on the agent from inside the Lima VM."""
    lima = shutil.which("limactl")
    if lima is None:
        return None
    script = (
        "import json,sys,urllib.request\n"
        "url='http://127.0.0.1:9400'+sys.argv[1]\n"
        "body=sys.argv[2]\n"
        "method=sys.argv[3]\n"
        "data=None if not body else body.encode()\n"
        "headers={'Accept':'application/json'}\n"
        "if data is not None:\n"
        "  headers['Content-Type']='application/json'\n"
        "token=sys.argv[4]\n"
        "if token:\n"
        "  headers['Authorization']='Bearer '+token\n"
        "req=urllib.request.Request(url,data=data,headers=headers,method=method)\n"
        "try:\n"
        f"  resp=urllib.request.urlopen(req,timeout={float(timeout)})\n"
        "  raw=resp.read().decode()\n"
        "except Exception:\n"
        "  raise SystemExit(2)\n"
        "sys.stdout.write(raw or '{}')\n"
    )
    result = subprocess.run(
        [
            lima,
            "shell",
            lima_instance_name(),
            "--",
            "python3",
            "-c",
            script,
            path,
            json.dumps(payload) if payload is not None else "",
            method,
            agent_token(),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    raw = (result.stdout or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else {}


def _agent_json(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 60.0,
) -> Dict[str, Any]:
    """GET/POST JSON on the host-agent probe URL (Lima fallback)."""
    url = probe_fc_url().rstrip("/") + path
    parsed = _http_json(method, url, payload, timeout=timeout)
    if parsed is not None:
        return parsed
    if compose_in_lima():
        parsed = _lima_http_json(method, path, payload, timeout=timeout)
        if parsed is not None:
            return parsed
    raise click.ClickException(
        f"Firecracker agent {method} {path} failed "
        f"(tried {url}"
        + (" and Lima :9400" if compose_in_lima() else "")
        + ")"
    )


def list_running_seat_ids() -> List[str]:
    """Worker ids listed on the host agent shelf (including mid-start seats)."""
    body = _agent_json("GET", "/shelf", timeout=5.0)
    ids: List[str] = []
    for seat in body.get("seats") or []:
        if not isinstance(seat, dict):
            continue
        worker_id = str(seat.get("worker_id") or "").strip()
        if not worker_id:
            continue
        ids.append(worker_id)
    return ids


def stop_seat(worker_id: str) -> Dict[str, Any]:
    """Terminate one seat (not hibernate)."""
    return _agent_json(
        "POST",
        "/lifecycle",
        {
            "worker_id": worker_id,
            "action": "stop",
            "hibernate": False,
            "timeout_seconds": 30,
        },
        timeout=90.0,
    )


def cleanup_firecracker_seats(
    *,
    probe_health: Optional[Callable[[str], bool]] = None,
    list_ids: Optional[Callable[[], List[str]]] = None,
    stop: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> int:
    """Best-effort terminate running seats. Leaves the agent and goldens up.

    No-op when the host agent is not reachable. Failures on individual
    seats are printed and do not abort ``local down``.
    """
    healthy = probe_health or agent_is_healthy
    if not healthy(probe_fc_url()):
        return 0
    try:
        worker_ids = (list_ids or list_running_seat_ids)()
    except Exception as exc:
        click.echo(
            f"Firecracker shelf listing failed ({type(exc).__name__}: {exc}); "
            "leaving seats as-is."
        )
        return 0
    stopper = stop or stop_seat
    stopped = 0
    for worker_id in worker_ids:
        try:
            result = stopper(worker_id)
            if result.get("success") is False:
                click.echo(
                    f"Firecracker stop {worker_id} failed: "
                    f"{result.get('error') or 'unknown error'}"
                )
                continue
            stopped += 1
        except Exception as exc:
            click.echo(
                f"Firecracker stop {worker_id} failed "
                f"({type(exc).__name__}: {exc})"
            )
    if stopped:
        click.echo(
            f"Stopped {stopped} Firecracker seat(s); "
            "host agent and goldens are still running."
        )
    elif worker_ids:
        click.echo("Firecracker host agent is up but no seats were stopped.")
    return stopped


def drop_offline_worker_rows(
    compose_command: Callable[[Sequence[str]], Sequence[str]],
    *,
    redis_cli: Optional[Callable[[Sequence[str]], str]] = None,
    tenant_redis_cli: Optional[Callable[[Sequence[str]], str]] = None,
    live_ids: Optional[Callable[[], List[str]]] = None,
) -> List[str]:
    """Drop Redis roster rows for workers that are not listening.

    A worker that stopped without leaving the roster (a replaced seat
    template's old container, a golden bake's ``core_fc_golden_*``) keeps a
    ``ready`` row until its registration expires, and ``ensure_tenant_seat``
    and routing would take it for a live worker. Keep every platform member
    (roster ``assigned_tenant_id`` is ``platform``, or a worker id in a
    ``motet:platform:members`` status row) and every running seat
    (``live_ids``, default: the Firecracker host agent's). Blank and
    platform workers' rows are unprefixed in the platform Valkey
    (``redis_cli``); a tenant's seats' rows are ``{tenant}:worker:*`` in its
    own Valkey (``tenant_redis_cli``, default: through the platform
    container's routing client), read for each tenant in the index.
    """
    keep: set[str] = set()
    try:
        keep.update((live_ids or list_running_seat_ids)())
    except Exception as exc:
        click.echo(f"Could not list running seats ({type(exc).__name__}: {exc}); keeping none by that list.")
    platform = redis_cli or (
        lambda args: _compose_redis_cli(compose_command, list(args))
    )
    tenant = tenant_redis_cli or (
        lambda args: _compose_routed_command(compose_command, list(args))
    )
    keep.update(_platform_member_worker_ids(platform))
    dropped = _drop_scope(platform, "", keep)
    for tenant_id in sorted(_lines(platform(["SMEMBERS", TENANT_INDEX_KEY]))):
        if tenant_id != PLATFORM_TENANT:
            dropped += _drop_scope(tenant, f"{tenant_id}:", keep)
    if dropped:
        click.echo(
            "Dropped offline worker roster rows: " + ", ".join(sorted(dropped))
        )
    return dropped


def _lines(raw: str) -> List[str]:
    return [line.strip() for line in (raw or "").splitlines() if line.strip() and not line.startswith("ERR")]


def _drop_scope(runner: Callable[[Sequence[str]], str], prefix: str, keep: set) -> List[str]:
    """Drop the rows under ``prefix`` (``""`` or ``{tenant}:``) of registered workers not in ``keep``."""
    dropped: List[str] = []
    for worker_id in _lines(runner(["SMEMBERS", f"{prefix}worker:registered"])):
        if worker_id in keep:
            continue
        registration = f"{prefix}worker:registration:{worker_id}"
        if not prefix and (runner(["HGET", registration, "assigned_tenant_id"]) or "").strip() == PLATFORM_TENANT:
            continue
        runner(["DEL", registration, f"{prefix}worker:tools:{worker_id}"])
        runner(["SREM", f"{prefix}worker:registered", worker_id])
        runner(["SREM", f"{prefix}worker:ready", worker_id])
        dropped.append(worker_id)
    return dropped


def _platform_member_worker_ids(runner: Callable[[Sequence[str]], str]) -> List[str]:
    """Worker ids in the platform members' status rows (one JSON row per line)."""
    ids: List[str] = []
    for line in (runner(["HVALS", PLATFORM_MEMBERS_KEY]) or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        worker_id = row.get("worker_id") if isinstance(row, dict) else None
        if worker_id:
            ids.append(str(worker_id))
    return ids


def live_platform_members(
    runner: Callable[[Sequence[str]], str],
    *,
    now: Optional[float] = None,
) -> List[str]:
    """Worker ids of the platform members with a live role record.

    A member is live while its status row in ``motet:platform:members`` was
    written in the last minute, the rule routing uses before it hands a
    command to the platform role. ``now`` defaults to the Valkey server's
    clock (``TIME``), so a skewed host clock does not age every row out.
    """
    if now is None:
        clock = (runner(["TIME"]) or "").split()
        now = float(clock[0]) if clock else time.time()
    live: List[str] = []
    for line in (runner(["HVALS", PLATFORM_MEMBERS_KEY]) or "").splitlines():
        try:
            row = json.loads(line)
            age = now - float(row.get("updated_at") or 0)
        except (ValueError, TypeError, AttributeError):
            continue
        worker_id = row.get("worker_id")
        if worker_id and age <= PLATFORM_MEMBER_ROW_MAX_AGE_S:
            live.append(str(worker_id))
    return sorted(set(live))


def compose_redis_query(
    compose_command: Callable[[Sequence[str]], Sequence[str]],
    args: Sequence[str],
) -> str:
    """Run ``redis-cli`` in the Compose Valkey service; raise ``RuntimeError`` when it fails."""
    cmd = list(
        compose_command(
            ["exec", "-T", REDIS_SERVICE, "redis-cli", "-n", REDIS_DB, *args]
        )
    )
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail or "redis-cli failed")
    return result.stdout or ""


def _compose_redis_cli(
    compose_command: Callable[[Sequence[str]], Sequence[str]],
    args: Sequence[str],
) -> str:
    return _roster_cleanup_run(
        compose_command(["exec", "-T", REDIS_SERVICE, "redis-cli", "-n", REDIS_DB, *args])
    )


def _compose_routed_command(
    compose_command: Callable[[Sequence[str]], Sequence[str]],
    args: Sequence[str],
) -> str:
    """Run one Valkey command on the key's own Valkey, through the platform container's routing client."""
    return _roster_cleanup_run(
        compose_command(["exec", "-T", PLATFORM_SERVICE, "python", "-c", _ROUTED_COMMAND, *args])
    )


def _roster_cleanup_run(command: Sequence[str]) -> str:
    cmd = list(command)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        click.echo(f"Redis roster cleanup skipped ({detail or 'redis-cli failed'}).")
        return ""
    return result.stdout or ""
