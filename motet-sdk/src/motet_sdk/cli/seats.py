"""
Motet - Seats CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15


Description:
    The operator's view of seats: what the registry says should be running,
    what the host last reported, what each seat's worker reports about
    itself, the platform workers, and the tenant verbs (ensure and
    release). Everything goes through the seats API; the CLI never talks to
    a host. A tenant admin can run ``seats tenant`` and ``seats ensure`` for
    its own organization; the rest needs the platform role. ``seats_group`` is registered on the main group in
    ``motet_sdk.cli.main``.

Dependencies:
    - click: the command group, options and the release confirmation
    - ._api: ``api_request`` (4xx/5xx handling, token refresh) and the
      ``--api-url`` option
    - ._auth: bearer headers from the stored login
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet seats list [--tenant acme] [--role mcp_server] [--state running] [--json]
    motet seats get core_a1b2c3d4
    motet seats hosts
    motet seats snapshots [--host seat-host-2] [--tenant acme] [--summary] [--json]
    motet seats drain seat-host-2
    motet seats platform [--json]
    motet seats tenant acme
    motet seats release acme [--keep 1] [--yes]
    motet seats release acme --include-valkey --yes   # to zero, then its Valkey asleep
    motet seats release core_a1b2c3d4 --yes           # one seat (a valkey_ seat: put to sleep)
    motet seats ensure acme

Notes:
    - Reads call ``GET /api/v1/seats``, ``/api/v1/seats/hosts``,
      ``/api/v1/seats/platform``, ``/api/v1/seats/{seat_id}`` and
      ``/api/v1/tenants/{id}/seats``; the
      verbs POST to ``/api/v1/tenants/{id}/seats/ensure`` and ``/release``,
      and one seat's release to ``/api/v1/seats/{seat_id}/release``.
    - ``release`` takes a tenant id or a seat id: an argument that starts
      with a seat role's prefix (``SEAT_ID_PREFIXES``: ``core_``,
      ``mcp_``, ``valkey_`` …) is a seat, unless ``--tenant`` says it
      names a tenant. It asks for confirmation unless ``--yes``; ``--keep 0``
      releases the tenant's MCP server seats too, and ``--include-valkey`` then puts the
      tenant's own Valkey to sleep (it exits 1 when the Valkey stays up).
      Both verbs block for the lifecycle worker's answer, so the HTTP
      timeout is the command timeout plus 30 s.
    - ``--json`` prints the raw response on the table commands; ``get``,
      ``release`` and ``ensure`` always print JSON.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._output import emit_json, json_flag, json_option


def _base(api_url: str) -> str:
    return normalize_base_url(api_url)


def _print_json(payload: Any) -> None:
    emit_json(payload)


def _seat_line(seat: Dict[str, Any]) -> str:
    owner = f" owner={seat['owner']}" if seat.get("owner") else ""
    service = f" service={seat['service_id']}" if seat.get("service_id") else ""
    lease = " vault-lease" if seat.get("has_lease") else ""
    live = seat.get("live") or {}
    load = f" live={live.get('state')} {live.get('active_commands', 0)}/{live.get('max_concurrency', 0)}" if live else ""
    devices = f" devices={len(seat['devices'])}" if seat.get("devices") else ""
    return (
        f"{seat.get('seat_id'):<28} {seat.get('label') or seat.get('role'):<14} {seat.get('tenant_id'):<12} "
        f"{seat.get('state'):<10} observed={seat.get('observed'):<10} host={seat.get('host_id') or '-'} "
        f"snapshot={seat.get('snapshot_id') or '-'}{load}{service}{owner}{lease}{devices}"
    )


@click.group("seats")
def seats_group() -> None:
    """Seats: the registry's intent joined with each host's last observation (admin)."""


@seats_group.command("list")
@click.option("--tenant", "tenant_id", default=None, help="Only this tenant's seats")
@click.option("--host", "host_id", default=None, help="Only seats on this host")
@click.option("--role", default=None, help="worker | mcp_server | workspace | bundle")
@click.option("--state", default=None, help="starting | running | hibernated | stopped")
@json_option(help="Print the raw response")
@api_url_option()
def list_seats(tenant_id: Optional[str], host_id: Optional[str], role: Optional[str], state: Optional[str], as_json: bool, api_url: str) -> None:
    """List seats."""
    params = {k: v for k, v in (("tenant_id", tenant_id), ("host_id", host_id), ("role", role), ("state", state)) if v}
    response = api_request("GET", f"{_base(api_url)}/api/v1/seats", headers=get_api_headers(), params=params or None)
    payload = response.json()
    if as_json:
        _print_json(payload)
        return
    seats = payload.get("seats") or []
    if not seats:
        click.echo("No seats in the registry.")
        return
    for seat in seats:
        click.echo(_seat_line(seat))
    click.echo(f"{len(seats)} seat(s)")


@seats_group.command("get")
@click.argument("seat_id")
@json_flag()
@api_url_option()
def get_seat(seat_id: str, api_url: str) -> None:
    """Show one seat and the seats it owns."""
    response = api_request("GET", f"{_base(api_url)}/api/v1/seats/{seat_id}", headers=get_api_headers())
    _print_json(response.json())


@seats_group.command("hosts")
@json_option(help="Print the raw response")
@api_url_option()
def list_hosts(as_json: bool, api_url: str) -> None:
    """Hosts with their cached shelf summary."""
    response = api_request("GET", f"{_base(api_url)}/api/v1/seats/hosts", headers=get_api_headers())
    payload = response.json()
    if as_json:
        _print_json(payload)
        return
    hosts = payload.get("hosts") or []
    if not hosts:
        click.echo("No seat hosts registered.")
        return
    for host in hosts:
        obs = host.get("observation") or {}
        adm = obs.get("admission") or {}
        age = host.get("observation_age_seconds")
        stamp = host.get("stamp") or {}
        worker_rootfs = str((stamp.get("rootfs") or {}).get("worker") or "")[:12] or "-"
        click.echo(
            f"{host.get('host_id'):<14} {host.get('state'):<8} {host.get('agent_url')}  "
            f"stamp={worker_rootfs} fc={stamp.get('firecracker_version') or '-'} "
            f"intended={host.get('intended_running')} running={len(obs.get('running_seat_ids') or [])} "
            f"vault={obs.get('vault_mode') or '-'} committed_ratio={adm.get('committed_ratio', '-')} "
            f"observed={'never' if age is None else f'{age}s ago'}{'' if host.get('observation_fresh') else ' (stale)'}"
        )
        hw = host.get("hardware") or {}
        if hw:
            click.echo(
                f"{'':<14} {hw.get('cpu_model', '-')}, {hw.get('cpus', '-')} cpus / {hw.get('cores', '-')} cores, "
                f"{_gib(int(hw.get('memory_mib') or 0) << 20)} memory, {hw.get('shelf_disk_gib', '-')} GiB shelf, "
                f"kernel {hw.get('kernel', '-')}"
            )
        offers = host.get("offers") or []
        if host.get("substrate", "firecracker") != "firecracker" or offers:
            click.echo(f"{'':<14} substrate={host.get('substrate') or '-'} offers={','.join(offers) or '-'}")


def _gib(size: Any) -> str:
    return f"{int(size or 0) / (1 << 30):.1f} GiB"


@seats_group.command("snapshots")
@click.option("--host", "host_id", default=None, help="Only copies on this host (--host '' for the bucket's)")
@click.option("--tenant", "tenant_id", default=None, help="Only this tenant's versions")
@click.option("--role", default=None, help="worker | mcp_server | workspace | bundle")
@click.option("--gone", "include_gone", is_flag=True, help="Also copies that left in the last 30 days")
@click.option("--summary", is_flag=True, help="Totals per host, role and tenant instead of the list")
@json_option(help="Print the raw response")
@api_url_option()
def list_snapshots(host_id: Optional[str], tenant_id: Optional[str], role: Optional[str], include_gone: bool,
                   summary: bool, as_json: bool, api_url: str) -> None:
    """Warm snapshot versions and where each copy is (the inventory; no host is asked)."""
    if summary:
        payload = api_request("GET", f"{_base(api_url)}/api/v1/seats/snapshots/summary", headers=get_api_headers()).json()
        if as_json:
            _print_json(payload)
            return
        for host in payload.get("hosts") or []:
            roles = " ".join(f"{r}={v.get('count')}/{_gib(v.get('bytes'))}" for r, v in sorted((host.get("by_role") or {}).items()))
            click.echo(f"{host.get('host_id'):<16} {host.get('count'):>5} versions {_gib(host.get('bytes')):>10}  {roles}")
        bucket = payload.get("bucket") or {}
        click.echo(f"{'(bucket)':<16} {bucket.get('count', 0):>5} versions for {bucket.get('tenants', 0)} tenants")
        click.echo("")
        for tenant in payload.get("tenants") or []:
            click.echo(f"{tenant.get('tenant_id'):<24} {tenant.get('count'):>4} versions {_gib(tenant.get('bytes')):>10}  on {', '.join(tenant.get('hosts') or [])}")
        return
    params = {k: v for k, v in (("host_id", host_id), ("tenant_id", tenant_id), ("role", role)) if v is not None}
    if include_gone:
        params["include_gone"] = "true"
    payload = api_request("GET", f"{_base(api_url)}/api/v1/seats/snapshots", headers=get_api_headers(), params=params or None).json()
    if as_json:
        _print_json(payload)
        return
    rows = payload.get("snapshots") or []
    if not rows:
        click.echo("No snapshots.")
        return
    for row in rows:
        where = "(bucket)" if row.get("in_bucket") else row.get("host_id")
        state = "gone" if row.get("gone_at") else ("pushed" if row.get("pushed_at") else "local")
        size = _gib(row.get("size_bytes")) if row.get("size_bytes") is not None else "-"
        click.echo(f"{row.get('snapshot_id'):<48} {where:<16} {row.get('role'):<10} {row.get('tenant_id'):<20} {state:<6} {size}")


@seats_group.command("drain")
@click.argument("host_id")
@json_option(help="Print the raw response")
@api_url_option()
def drain_report(host_id: str, as_json: bool, api_url: str) -> None:
    """What draining, losing or reinstalling a host would make cold: the versions only it holds."""
    payload = api_request("GET", f"{_base(api_url)}/api/v1/seats/hosts/{host_id}/drain", headers=get_api_headers()).json()
    if as_json:
        _print_json(payload)
        return
    click.echo(f"{host_id}: {payload.get('count')} versions, {_gib(payload.get('bytes'))}; "
               f"{payload.get('safe_elsewhere')} also on another host or in the bucket")
    only = payload.get("only_here") or []
    if not only:
        click.echo("Every version here is held elsewhere: no wake would be cold.")
        return
    click.echo(f"Only here ({len(only)}): tenants {', '.join(payload.get('only_here_tenants') or [])}")
    for row in only:
        click.echo(f"  {row.get('snapshot_id'):<48} {row.get('role'):<10} {row.get('tenant_id')}")


@seats_group.command("platform")
@json_option(help="Print the raw response")
@api_url_option()
def platform_workers(as_json: bool, api_url: str) -> None:
    """The platform workers: each member's heartbeat, lanes and command check, and what waits on the role's streams."""
    payload = api_request("GET", f"{_base(api_url)}/api/v1/seats/platform", headers=get_api_headers()).json()
    if as_json:
        _print_json(payload)
        return
    click.echo(f"status={payload.get('status')} members_live={payload.get('members_live')} "
               f"heartbeat={payload.get('heartbeat_age_seconds')}s")
    for member in payload.get("members") or []:
        lanes = " ".join(f"{name}={lane.get('inflight')}/{lane.get('budget')} (peak {lane.get('peak')})"
                         for name, lane in sorted((member.get("lanes") or {}).items()))
        missing = member.get("missing_commands") or []
        click.echo(f"  {member.get('member'):<14} {member.get('worker_id', ''):<20} heartbeat={member.get('heartbeat_age_seconds')}s "
                   f"{lanes} backlog={member.get('backlog', 0)} lag_peak={member.get('loop_lag_peak_ms')}ms "
                   f"rss={member.get('rss_mib')}MiB{' missing=' + ','.join(missing) if missing else ''}")
    for stream in payload.get("streams") or []:
        click.echo(f"  {stream.get('stream'):<24} waiting={stream.get('lag')} delivered={stream.get('pending')}")


@seats_group.command("host-add")
@click.argument("host_id")
@click.argument("agent_url")
@click.option("--state", type=click.Choice(["active", "draining"]), default="active", show_default=True)
@api_url_option()
def add_host(host_id: str, agent_url: str, state: str, api_url: str) -> None:
    """Add a Firecracker host to the fleet, or change the URL it is reached at."""
    response = api_request(
        "POST", f"{_base(api_url)}/api/v1/seats/hosts", headers=get_api_headers(),
        json={"host_id": host_id, "agent_url": agent_url, "state": state},
    )
    _print_json(response.json())


@seats_group.command("host-state")
@click.argument("host_id")
@click.argument("state", type=click.Choice(["active", "draining"]))
@json_flag()
@api_url_option()
def set_host_state(host_id: str, state: str, api_url: str) -> None:
    """Set whether a host takes new seats (draining takes none; its seats run on until released)."""
    response = api_request("PATCH", f"{_base(api_url)}/api/v1/seats/hosts/{host_id}", headers=get_api_headers(), json={"state": state})
    _print_json(response.json())


@seats_group.command("tenant")
@click.argument("tenant_id")
@json_option(help="Print the raw response")
@api_url_option()
def tenant_seats(tenant_id: str, as_json: bool, api_url: str) -> None:
    """A tenant's seats by role, idle marker and TTL."""
    response = api_request("GET", f"{_base(api_url)}/api/v1/tenants/{tenant_id}/seats", headers=get_api_headers())
    payload = response.json()
    if as_json:
        _print_json(payload)
        return
    ttl = payload.get("idle_ttl_seconds")
    idle_for = payload.get("idle_for_seconds")
    click.echo(
        f"tenant={payload.get('tenant_id')} desired_workers={payload.get('desired_workers')} "
        f"ready_workers={len(payload.get('ready_workers') or [])} "
        f"idle_ttl={'never' if ttl is None else f'{ttl}s'} idle_for={'-' if idle_for is None else f'{idle_for}s'}"
    )
    for role, seats in sorted((payload.get("by_role") or {}).items()):
        click.echo(f"  {role}:")
        for seat in seats:
            click.echo("    " + _seat_line(seat))


# The seat roles' id prefixes (the platform's role table holds the same; a unit test keeps them equal).
SEAT_ID_PREFIXES = ("core_", "mcp_", "workspace_", "bundle_", "media_", "broker_", "valkey_")


def is_seat_id(value: str) -> bool:
    """Whether ``value`` reads as a seat id (a seat role's prefix) rather than a tenant id."""
    return value.startswith(SEAT_ID_PREFIXES)


@seats_group.command("release")
@click.argument("target", metavar="TENANT_OR_SEAT")
@click.option("--tenant", "as_tenant", is_flag=True, help="TENANT_OR_SEAT names a tenant even though it starts like a seat id")
@click.option("--keep", type=int, default=0, show_default=True, help="A tenant: worker seats to leave running; 0 releases its MCP server seats too")
@click.option("--include-valkey", is_flag=True, help="A tenant: after the release to zero, put its own Valkey to sleep (no sleep grace)")
@click.option("--valkey-wait-seconds", type=float, default=120.0, show_default=True,
              help="Seconds to keep asking while undrained entries, a busy gateway or stopped seats' records keep the Valkey up")
@click.option("--reason", default="operator", show_default=True)
@click.option("--timeout-seconds", type=int, default=600, show_default=True)
@click.option("--yes", is_flag=True, help="Skip the confirmation")
@api_url_option()
def release_seats(target: str, as_tenant: bool, keep: int, include_valkey: bool, valkey_wait_seconds: float, reason: str,
                  timeout_seconds: int, yes: bool, api_url: str) -> None:
    """Release a tenant's seats (what the idle sweep does on its own), or one seat."""
    if is_seat_id(target) and not as_tenant:
        _release_one_seat(target, valkey_wait_seconds=valkey_wait_seconds, keep=keep, include_valkey=include_valkey,
                          reason=reason, timeout_seconds=timeout_seconds, yes=yes, api_url=api_url)
        return
    if include_valkey and keep:
        raise click.UsageError("--include-valkey releases to zero: it needs --keep 0")
    what = "to zero (workers, then its MCP server seats)" if keep == 0 else f"down to {keep} worker seat(s)"
    if include_valkey:
        what += ", then put its Valkey to sleep"
    if not yes and not click.confirm(f"Release tenant {target!r} {what}?", default=False):
        click.echo("Aborted.")
        return
    body: Dict[str, Any] = {"keep": keep, "reason": reason, "timeout_seconds": timeout_seconds}
    if include_valkey:
        body.update(include_valkey=True, valkey_wait_seconds=valkey_wait_seconds)
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants/{target}/seats/release",
        headers=get_api_headers(),
        json=body,
        timeout=timeout_seconds + 30,
    )
    payload = response.json()
    _print_json(payload)
    valkey = (payload.get("result") or {}).get("valkey") if isinstance(payload, dict) else None
    if include_valkey and not (isinstance(valkey, dict) and valkey.get("status") == "asleep"):
        why = (valkey.get("reason") or valkey.get("status")) if isinstance(valkey, dict) else "the answer does not say it sleeps"
        raise click.ClickException(f"the seats are released; its Valkey stays up: {why}")


def _release_one_seat(seat_id: str, *, valkey_wait_seconds: float, keep: int, include_valkey: bool, reason: str,
                      timeout_seconds: int, yes: bool, api_url: str) -> None:
    """``seats release <seat_id>``: one seat with its role's usual outcome (a tenant's Valkey: put to sleep)."""
    if keep or include_valkey:
        raise click.UsageError("--keep and --include-valkey are for a tenant; pass --tenant if this names one")
    if not yes and not click.confirm(f"Release seat {seat_id!r}?", default=False):
        click.echo("Aborted.")
        return
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/seats/{seat_id}/release",
        headers=get_api_headers(),
        json={"reason": reason, "valkey_wait_seconds": valkey_wait_seconds, "timeout_seconds": timeout_seconds},
        timeout=timeout_seconds + 30,
    )
    _print_json(response.json())


@seats_group.command("move")
@click.argument("tenant_id")
@click.option("--host", "host_id", default="", help="Target seat host id; empty picks the least loaded active host")
@click.option("--reason", default="operator", show_default=True)
@click.option("--push-wait-seconds", type=float, default=120.0, show_default=True, help="Seconds to wait for each host's push of a seat's version and volume")
@click.option("--timeout-seconds", type=int, default=900, show_default=True)
@click.option("--yes", is_flag=True, help="Skip the confirmation")
@api_url_option()
def move_seats(tenant_id: str, host_id: str, reason: str, push_wait_seconds: float, timeout_seconds: int, yes: bool, api_url: str) -> None:
    """Move a tenant to another host: release it, push its versions and volumes, and re-home its seats there."""
    where = f"to host {host_id!r}" if host_id else "to the least loaded active host"
    if not yes and not click.confirm(f"Release tenant {tenant_id!r} and move its seats {where}?", default=False):
        click.echo("Aborted.")
        return
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/seats/move",
        headers=get_api_headers(),
        json={"host_id": host_id, "reason": reason, "push_wait_seconds": push_wait_seconds, "timeout_seconds": timeout_seconds},
        timeout=timeout_seconds + 30,
    )
    _print_json(response.json())


@seats_group.command("ensure")
@click.argument("tenant_id")
@click.option("--worker-id", default=None, help="Seat id to wake or claim")
@click.option("--timeout-seconds", type=int, default=360, show_default=True)
@api_url_option()
def ensure_seats(tenant_id: str, worker_id: Optional[str], timeout_seconds: int, api_url: str) -> None:
    """Wake or claim a worker seat for a tenant."""
    body: Dict[str, Any] = {"timeout_seconds": timeout_seconds}
    if worker_id:
        body["worker_id"] = worker_id
    response = api_request(
        "POST",
        f"{_base(api_url)}/api/v1/tenants/{tenant_id}/seats/ensure",
        headers=get_api_headers(),
        json=body,
        timeout=timeout_seconds + 30,
    )
    _print_json(response.json())


__all__ = ["seats_group"]
