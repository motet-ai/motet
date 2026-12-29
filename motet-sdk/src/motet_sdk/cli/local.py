"""
Motet - Local Docker Stack CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Local development stack commands for starting, stopping, restarting, and
    inspecting the distributed Docker Compose environment. ``local up`` and
    ``local recreate`` write Redis TLS material under ``tls/`` when that
    directory is missing so the ``redis-tls`` proxy can start on a clean clone,
    and the device relay's certificate (``tls/device-relay.crt`` and
    ``.key``, with ``tls/device-relay-ca.crt`` that devices verify it with)
    when it is missing, and again when a device could no longer verify
    the relay with it (expired or within 7 days of it, or a CA that does
    not say it signs certificates); without openssl, or when openssl
    fails, they stop with an error, since the relay cannot start without
    it. After a replacement the relay has to restart and each device has
    to register again; ``local up`` says so.
    ``motet local mode lima`` (or ``--worker-backend firecracker``)
    points the lifecycle worker at a Firecracker host agent and, on a
    Mac, runs Compose inside the Lima VM so seats and Valkey share one
    Linux host.

    Every tenant's workers and MCP servers run in seats, made on demand from
    the seat templates (``worker-1``, ``media-1``, ``seat-runtime``, Compose
    profile ``seat-templates``), which ``local up`` creates and leaves
    stopped. ``local up`` then warms the seeded tenant (``acme``) unless
    ``--no-warm`` is passed. ``local status``, ``logs`` and ``restart``
    know the seats as well as the Compose services.

Dependencies:
    - click: CLI framework
    - subprocess: compose/docker command execution
    - motet_sdk.cli._api: optional workers readiness check for doctor/status
    - motet_sdk.cli._auth: API headers for readiness checks
    - motet_sdk.cli._firecracker_local: Compose Valkey query for the platform role record

Usage:
    motet local up
    motet local up --no-warm
    motet local mode lima
    motet local up --worker-backend firecracker
    motet local down
    motet local recreate
    motet local recreate worker-inference
    motet local restart
    motet local status
    motet local logs --follow platform
    motet local logs --tenant acme --role mcp_server --follow
    motet local doctor

Notes:
    - Uses docker-compose.distributed.yml from the repository root: the file
      ``MOTET_COMPOSE_FILE`` names, else the one in the current folder or a
      folder above it. The local stack runs from a clone of the Motet
      repository; outside one, every ``local`` command that needs the
      stack stops and says so.
    - ``local up`` publishes the catalog file's MCP servers as mcp bundles
      in the platform container (``motet.core.bundles.operator_mcp``), the
      test servers for ``acme``, as a deploy's ``finish-deploy`` does. It
      first builds the images of those servers this engine lacks, from their
      Dockerfiles in this tree (``_build_operator_mcp_images``).
    - ``local up`` pulls Motet-bearing images from MOTET_IMAGE_REGISTRY when the
      tag is not local. ``--build`` rebuilds those images from this tree.
    - The stack's ports are published on 127.0.0.1 unless
      ``MOTET_BIND_ADDRESS`` names another address. ``local up`` and
      ``local recreate`` publish them on every address in Firecracker mode,
      and the preview relay's workspace port on the bridge gateway with
      Docker Engine on Linux (``_ensure_bind_env``).
    - Defaults to orphan cleanup on down/restart to avoid stale containers.
    - SSO login stores OAuth state in Redis through ``redis-tls``. A missing
      ``tls/`` directory leaves that hostname unresolvable while the proxy
      crash-loops; ``local up`` generates certificates before compose starts.
    - Each MCP server runs in an MCP server seat, a container the platform
      worker starts (label ``motet.seat.id``), not a Compose service.
    - Seat commands act on this stack's seats only: a seat labelled
      ``motet.seat.stack`` with another Compose project is another stack's
      on the same daemon (``_seat_containers``). ``local down`` removes every
      container of this stack's seats after compose down, a gated workspace's
      egress gate (label ``motet.seat.gate``) among them, unless
      ``--no-mcp-docker-cleanup`` is set.
    - ``local mode lima`` persists in ``~/.motet/config.json``. Later
      ``local up`` / ``down`` / ``status`` run Compose in the Lima VM
      (override with ``--worker-backend`` or ``MOTET_FC_COMPOSE_IN_LIMA``).
    - Firecracker / lima mode requires a reachable ``motet-firecracker``
      agent (probe ``MOTET_FC_HOST_PROBE_URL``, default http://127.0.0.1:9400,
      with a Lima-internal fallback) and Lima/KVM when that probe fails.
    - ``local down`` stops running Firecracker seats when that probe succeeds
      (``--no-fc-seat-cleanup`` skips). The host agent and goldens stay up.
    - The seat templates never run. ``local recreate`` updates them in
      place (``create --force-recreate``) and does not start them; ``local
      restart`` skips them, stops the running seat containers (label
      ``motet.seat.role``; a restarted seat would hold a revoked lease)
      except each tenant's own Valkey, which holds data, not code, and
      warms the seeded tenant again, so seats come back with the
      checkout's current code. ``local down`` removes them with the stack.
    - ``local status`` and ``local doctor`` count workers from the readiness
      API and report the platform worker from its role record (a
      ``motet:platform:members`` row written in the last minute), read with
      ``redis-cli`` in the Compose Valkey service.
    - ``local doctor`` counts services from ``docker compose ps --format
      json``, one JSON object per line or a single JSON array.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import time
from typing import Callable, List, Optional, Sequence

import click
import yaml

from motet_sdk._version import get_version

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from ._config import set_cli_config_value
from ._output import CliError
from ._firecracker_local import (
    LOCAL_MODES,
    WORKER_BACKENDS,
    apply_worker_backend,
    backend_for_mode,
    cleanup_firecracker_seats,
    compose_in_lima,
    compose_redis_query,
    drop_offline_worker_rows,
    lima_compose_file,
    lima_shell_prefix,
    list_running_seat_ids,
    live_platform_members,
    print_lima_compose_notes,
    resolve_worker_backend,
    resolved_local_mode,
)

DEFAULT_IMAGE_REGISTRY = "ghcr.io/motet-ai"
# The seat templates: Compose services every tenant's seats are cloned from.
# They belong to no tenant and are created stopped, never started.
SEAT_TEMPLATE_PROFILE = "seat-templates"
SEAT_TEMPLATE_SERVICES = ("worker-1", "media-1", "seat-runtime")
# Tenants ``local up`` warms: the one the stack seeds (vault-init's MOTET_SEED_TENANT_DOMAINS).
DEFAULT_WARM_TENANTS = ("acme",)
WARM_PLATFORM_WAIT_SECONDS = 180
SEAT_LABEL_ROLE = "motet.seat.role"
SEAT_LABEL_TENANT = "motet.seat.tenant"
SEAT_LABEL_ID = "motet.seat.id"
# The Compose project a seat belongs to; several stacks can share one Docker daemon.
SEAT_LABEL_STACK = "motet.seat.stack"
# The bundle container of a bundle seat's pair: part of that seat, not a seat of its own.
BUNDLE_PROCESS_ROLE = "bundle_process"
# A gated skill workspace's egress gate container (``<seat container>-gate``): it carries the seat's id
# under this label and the stack label, and no role label.
SEAT_LABEL_GATE = "motet.seat.gate"


def _ensure_image_pin_env() -> None:
    """Set compose image pins from the product version when unset."""
    os.environ.setdefault("MOTET_IMAGE_REGISTRY", DEFAULT_IMAGE_REGISTRY)
    if not (os.environ.get("MOTET_IMAGE_TAG") or "").strip():
        os.environ["MOTET_IMAGE_TAG"] = f"v{get_version()}"


BIND_ADDRESS_ENV = "MOTET_BIND_ADDRESS"
PREVIEW_BIND_ADDRESS_ENV = "MOTET_PREVIEW_RELAY_BIND_ADDRESS"
EVERY_ADDRESS = "0.0.0.0"


def _compose_setting(root: Path, name: str) -> str:
    """A setting as Compose reads it: the environment, else the ``.env`` beside the compose file."""
    value = (os.environ.get(name) or "").strip()
    if value:
        return value
    try:
        lines = (root / ".env").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    for line in reversed(lines):
        key, sep, raw = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name:
            return raw.split(" #", 1)[0].strip().strip("\"'")
    return ""


def _linux_engine_bridge_gateway() -> str:
    """The address ``host.docker.internal`` is on a Docker Engine running on this Linux machine; else ``""``.

    Docker Desktop (on any system) forwards that name to 127.0.0.1 itself.
    """
    if platform.system() != "Linux":
        return ""
    engine = subprocess.run(["docker", "info", "--format", "{{.OperatingSystem}}"],
                            capture_output=True, text=True, check=False)
    if engine.returncode != 0 or "Docker Desktop" in (engine.stdout or ""):
        return ""
    bridge = subprocess.run(["docker", "network", "inspect", "bridge", "--format",
                             "{{range .IPAM.Config}}{{.Gateway}} {{end}}"],
                            capture_output=True, text=True, check=False)
    gateways = [g for g in (bridge.stdout or "").split() if re.fullmatch(r"\d+(\.\d+){3}", g)]
    if bridge.returncode != 0 or not gateways:
        click.echo("Docker's bridge gateway was not found: workspace previews will not open. "
                   f"Set {PREVIEW_BIND_ADDRESS_ENV} to the address host.docker.internal has in a container.")
        return ""
    return gateways[0]


def _ensure_bind_env(root: Path, backend: str) -> None:
    """Where the published ports listen, for what has to reach them from outside this machine's loopback.

    The compose file's default is 127.0.0.1. Firecracker seats dial the
    datastores, the gateway and the API at the Compose host, so that mode
    publishes on every address. On Docker Engine on Linux a workspace dials
    the preview relay at the bridge gateway. A setting the person made stays.
    """
    if backend == "firecracker" and not _compose_setting(root, BIND_ADDRESS_ENV):
        os.environ[BIND_ADDRESS_ENV] = EVERY_ADDRESS
        click.echo("Firecracker seats reach the stack over the network: its ports are published on every address "
                   f"of the Compose host (set {BIND_ADDRESS_ENV} to choose one).")
    if _compose_setting(root, PREVIEW_BIND_ADDRESS_ENV) or _compose_setting(root, BIND_ADDRESS_ENV) == EVERY_ADDRESS:
        return
    gateway = _linux_engine_bridge_gateway()
    if gateway:
        os.environ[PREVIEW_BIND_ADDRESS_ENV] = gateway


# What decides what the images install: a pre-release checkout's images are
# built from this tree, so they are rebuilt when any of these change.
IMAGE_INPUT_GLOBS = (
    "docker/locked/*.txt",
    "pyproject.toml",
    "motet-sdk/pyproject.toml",
    "docker/images/*/Dockerfile",
    "docker/images/*/*.sh",
    "docker/images/*/requirements*.txt",
)
IMAGE_INPUTS_RECORD = Path(".motet") / "local-images.inputs"
_PRERELEASE = re.compile(r"(?:\.dev|a|b|rc)\d*$")


def _image_inputs_digest(root: Path) -> str:
    """sha256 over the image input files (paths and contents), in path order."""
    digest = hashlib.sha256()
    paths = sorted({p for pattern in IMAGE_INPUT_GLOBS for p in root.glob(pattern) if p.is_file()})
    for path in paths:
        digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def _prerelease_rebuild_needed(root: Path) -> bool:
    """A pre-release checkout on its own tag whose image inputs changed since the last local build.

    Its images are built from this tree (they are not published), so once
    built they would otherwise be reused after the requirements moved on.
    A released version pulls its published images; an explicit
    MOTET_IMAGE_TAG is the operator's choice. Neither is rebuilt.
    """
    _ensure_image_pin_env()
    version = get_version()
    if not _PRERELEASE.search(version) or os.environ.get("MOTET_IMAGE_TAG") != f"v{version}":
        return False
    record = root / IMAGE_INPUTS_RECORD
    try:
        recorded = record.read_text(encoding="utf-8").strip()
    except OSError:
        recorded = ""
    return recorded != _image_inputs_digest(root)


def _record_image_inputs(root: Path) -> None:
    """After a build from this tree: the image inputs it was built from."""
    record = root / IMAGE_INPUTS_RECORD
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(_image_inputs_digest(root) + "\n", encoding="utf-8")


COMPOSE_FILE_NAME = "docker-compose.distributed.yml"


def find_compose_file() -> Optional[Path]:
    """The local stack's compose file, or None outside a clone.

    ``MOTET_COMPOSE_FILE`` when it is set (a path that does not exist is an
    ``input`` failure), else ``docker-compose.distributed.yml`` in the current
    folder or one of the ten above it.
    """
    env_path = os.environ.get("MOTET_COMPOSE_FILE")
    if env_path:
        named = Path(env_path).expanduser().resolve()
        if not named.is_file():
            raise CliError(f"MOTET_COMPOSE_FILE names {named}, which is not a file.", kind="input",
                           hint=f"Point it at the {COMPOSE_FILE_NAME} of a clone of the Motet repository, or unset it.")
        return named
    candidate = Path.cwd()
    for _ in range(10):
        repo_file = candidate / COMPOSE_FILE_NAME
        if repo_file.exists():
            return repo_file
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return None


def _get_compose_file() -> Path:
    """The local stack's compose file; outside a clone, a ``CliError`` that says where the stack comes from."""
    found = find_compose_file()
    if found is None:
        raise CliError(
            f"The local stack runs from a clone of the Motet repository, and there is no {COMPOSE_FILE_NAME} "
            f"in {Path.cwd()} or a folder above it.",
            kind="input",
            hint=f"Run this from the clone, or set MOTET_COMPOSE_FILE to its {COMPOSE_FILE_NAME}. "
                 "The other commands need no clone: they talk to the API at --api-url / MOTET_API_URL.",
        )
    return found


def compose_binary() -> List[str]:
    """``docker compose`` on this machine, once the Compose plugin answers; a ClickException otherwise."""
    try:
        probe = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as e:
        raise click.ClickException("The docker CLI is not on PATH.") from e
    if probe.returncode != 0:
        raise click.ClickException(
            "'docker compose' is not available: install the Docker Compose plugin."
        )
    return ["docker", "compose"]


def _compose_command(args: List[str]) -> List[str]:
    """Build compose command against distributed stack file."""
    _ensure_image_pin_env()
    if compose_in_lima():
        return [
            *lima_shell_prefix(),
            "docker",
            "compose",
            "-f",
            lima_compose_file(),
            *args,
        ]
    return [*compose_binary(), "-f", str(_get_compose_file()), *args]


def _docker_command(args: List[str]) -> List[str]:
    """Docker CLI on this machine, or inside Lima when Compose runs there."""
    if compose_in_lima():
        return [*lima_shell_prefix(), "docker", *args]
    return ["docker", *args]


def _tls_material_present(repo_root: Path) -> bool:
    """Return True when stunnel can load a Redis server certificate from tls/."""
    tls_dir = repo_root / "tls"
    return (tls_dir / "redis.crt").is_file() and (tls_dir / "redis.key").is_file()


def _generate_minimal_tls_certs(tls_dir: Path) -> None:
    """Write a self-signed Redis server certificate with host openssl."""
    openssl = shutil.which("openssl")
    if openssl is None:
        raise click.ClickException(
            "openssl is required to generate tls/ certificates for redis-tls. "
            "Install openssl, or run docker/redis/generate-tls-certs.sh."
        )
    tls_dir.mkdir(parents=True, exist_ok=True)
    redis_key = tls_dir / "redis.key"
    redis_crt = tls_dir / "redis.crt"
    result = subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(redis_key),
            "-out",
            str(redis_crt),
            "-days",
            "365",
            "-subj",
            "/CN=redis-tls/O=Motet/C=US",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "unknown error").strip()
        raise click.ClickException(f"Failed to generate tls/ certificates: {details}")
    ca_crt = tls_dir / "ca.crt"
    if not ca_crt.exists():
        shutil.copyfile(redis_crt, ca_crt)
    redis_key.chmod(0o600)
    redis_crt.chmod(0o644)
    ca_crt.chmod(0o644)


# The names a device reaches the local relay by: this machine, and the relay's compose service.
DEVICE_RELAY_NAMES = ("localhost", "device-relay")
DEVICE_RELAY_IPS = ("127.0.0.1",)


#: A device relay certificate with less than this left is made again.
DEVICE_RELAY_CERT_RENEW_SECONDS = 7 * 24 * 3600
DEVICE_RELAY_CERT_DAYS = 365

_DEVICE_RELAY_CA_CONFIG = """[req]
distinguished_name = dn
prompt = no
x509_extensions = v3_ca
[dn]
CN = Motet local device relay CA
O = Motet
C = US
[v3_ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
"""


def _device_relay_cert_problem(openssl: str, crt: Path, ca: Path) -> Optional[str]:
    """Why a device could not verify the relay with these files; None when it can.

    A device verifies the relay the way Python's default TLS settings do:
    both certificates in date, the CA marked as one that signs certificates
    (key usage), and the relay's certificate signed by it.
    """
    for path in (crt, ca):
        ends = subprocess.run([openssl, "x509", "-in", str(path), "-noout", "-checkend",
                               str(DEVICE_RELAY_CERT_RENEW_SECONDS)], check=False, capture_output=True, text=True)
        if ends.returncode != 0:
            return f"tls/{path.name} has expired or expires within 7 days"
    text = subprocess.run([openssl, "x509", "-in", str(ca), "-noout", "-text"], check=False, capture_output=True,
                          text=True).stdout
    if "Certificate Sign" not in text:
        return f"tls/{ca.name} is not marked as a certificate that signs others (no key usage)"
    verify = subprocess.run([openssl, "verify", "-x509_strict", "-CAfile", str(ca), str(crt)], check=False,
                            capture_output=True, text=True)
    if verify.returncode != 0:
        details = (verify.stderr or verify.stdout or "unknown error").strip().splitlines()[-1][:200]
        return f"tls/{crt.name} is not accepted with tls/{ca.name} ({details})"
    return None


def _ensure_device_relay_cert(repo_root: Path | None = None) -> bool:
    """The local device relay's TLS certificate: tls/device-relay.crt and .key.

    Signed by a CA of its own, tls/device-relay-ca.crt, which is what a
    device verifies the relay with (the API hands it out at registration);
    the CA's key is not kept. Names: localhost and device-relay, and IP
    127.0.0.1. Both are made when missing, and made again when a device
    could no longer verify the relay with them (expired or within 7 days of
    it, a CA with no key usage, a certificate the CA did not sign).

    Returns:
        True when existing files were replaced: the relay has to restart
        and every device has to register again.

    Raises:
        click.ClickException: openssl is missing or fails; the relay cannot
            start without its certificate.
    """
    root = repo_root or _get_compose_file().parent
    tls_dir = root / "tls"
    crt, key, ca_out = tls_dir / "device-relay.crt", tls_dir / "device-relay.key", tls_dir / "device-relay-ca.crt"
    openssl = shutil.which("openssl")
    replacing = crt.is_file() and key.is_file() and ca_out.is_file()
    if openssl is None:
        if replacing:
            return False  # nothing to check them with: the stack starts with what it has
        raise click.ClickException("openssl is required to make the device relay's TLS certificate "
                                   "(tls/device-relay.crt); install openssl and run this again.")
    if replacing:
        problem = _device_relay_cert_problem(openssl, crt, ca_out)
        if problem is None:
            return False
        click.echo(f"Making the device relay's TLS certificate again: {problem}.")
    tls_dir.mkdir(parents=True, exist_ok=True)
    san = ",".join([*(f"DNS:{name}" for name in DEVICE_RELAY_NAMES), *(f"IP:{ip}" for ip in DEVICE_RELAY_IPS)])
    subject = "/CN=device-relay/O=Motet/C=US"
    days = str(DEVICE_RELAY_CERT_DAYS)
    ca_key, ca_cnf, serial = tls_dir / "device-relay-ca.key", tls_dir / "device-relay-ca.cnf", tls_dir / "device-relay-ca.srl"
    csr, ext = tls_dir / "device-relay.csr", tls_dir / "device-relay.ext"
    ca_cnf.write_text(_DEVICE_RELAY_CA_CONFIG, encoding="utf-8")
    ext.write_text(f"subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\n"
                   "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
                   "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n", encoding="utf-8")
    steps = [
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(ca_key), "-out", str(ca_out),
         "-days", days, "-sha256", "-config", str(ca_cnf)],
        [openssl, "req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(csr),
         "-subj", subject],
        [openssl, "x509", "-req", "-in", str(csr), "-CA", str(ca_out), "-CAkey", str(ca_key), "-CAcreateserial",
         "-CAserial", str(serial), "-out", str(crt), "-days", days, "-sha256", "-extfile", str(ext)],
    ]
    try:
        for argv in steps:
            result = subprocess.run(argv, check=False, capture_output=True, text=True)
            if result.returncode != 0:
                details = (result.stderr or result.stdout or "unknown error").strip()[:200]
                raise click.ClickException(f"Could not make the device relay's TLS certificate ({details}); "
                                           "the relay cannot start without it.")
    finally:
        for leftover in (csr, ext, ca_cnf, serial, ca_key):
            leftover.unlink(missing_ok=True)
    key.chmod(0o600)
    for path in (crt, ca_out):
        path.chmod(0o644)
    return replacing


#: What ``local up`` says after it replaced the device relay's certificate.
DEVICE_RELAY_CERT_REPLACED_NOTE = (
    "The device relay has a new certificate. Restart the relay to use it (motet local restart device-relay), "
    "then register each device again (motet device register) and start it."
)
#: The same when the relay is being recreated anyway.
DEVICE_RELAY_CERT_REREGISTER_NOTE = (
    "The device relay has a new certificate. Register each device again (motet device register) and start it."
)


def _ensure_local_tls_certs(repo_root: Path | None = None) -> None:
    """Create tls/ on a clean clone so redis-tls has certificates to load."""
    root = repo_root or _get_compose_file().parent
    if _tls_material_present(root):
        return
    script = root / "docker" / "redis" / "generate-tls-certs.sh"
    click.echo("Generating local Redis TLS certificates (tls/ is missing on a clean clone)...")
    if script.is_file() and shutil.which("bash") is not None:
        result = subprocess.run(
            ["bash", str(script)],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and _tls_material_present(root):
            return
        details = (result.stderr or result.stdout or "unknown error").strip()
        click.echo(f"generate-tls-certs.sh failed ({details}); trying openssl directly.")
    _generate_minimal_tls_certs(root / "tls")
    if not _tls_material_present(root):
        raise click.ClickException(
            "Failed to create tls/redis.crt and tls/redis.key required by redis-tls."
        )


def _seat_gate_containers() -> List[str]:
    """This stack's workspace gate containers (label ``motet.seat.gate``), by name."""
    fmt = "\t".join(["{{.Names}}", f'{{{{.Label "{SEAT_LABEL_STACK}"}}}}'])
    result = subprocess.run(
        _docker_command(["ps", "-a", "--filter", f"label={SEAT_LABEL_GATE}", "--format", fmt]),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    project = _compose_project_name()
    names = []
    for line in (result.stdout or "").splitlines():
        name, _, stack = line.partition("\t")
        if name.strip() and _ours(stack, project):
            names.append(name.strip())
    return names


def _cleanup_motet_seat_containers() -> int:
    """Force-remove every container of this stack's Docker seats: the platform worker mints them, not Compose.

    Seats are created with ``docker run`` from inside the platform worker and
    carry no Compose service, so ``docker compose down`` - even with
    ``--remove-orphans`` - does not see them. A seat's containers are its
    own (``_seat_containers``, a bundle seat's bundle container among them)
    and a gated workspace's egress gate (``_seat_gate_containers``), which
    shares the seat's ``-run`` volume. Another stack's seats on the same
    daemon are left alone.
    """
    ids = [row["name"] for row in _seat_containers()] + _seat_gate_containers()
    removed = 0
    for cid in ids:
        rm = subprocess.run(
            _docker_command(["rm", "-f", cid]),
            capture_output=True,
            text=True,
            check=False,
        )
        if rm.returncode == 0:
            removed += 1
    return removed


def _create_seat_templates(*, build: bool = False, force_recreate: bool = False,
                           services: Sequence[str] = SEAT_TEMPLATE_SERVICES) -> None:
    """Create the seat templates without starting them (``compose create``; recreated when their config changed)."""
    args = ["--profile", SEAT_TEMPLATE_PROFILE, "create"]
    if build:
        args.append("--build")
    if force_recreate:
        args.append("--force-recreate")
    cmd = _compose_command([*args, *services])
    click.echo(f"$ {' '.join(cmd)}")
    _run_or_fail(cmd, stream=True)
    # A template that replaced a running container (a worker it used to be)
    # leaves that worker's ready row behind; routing would still pick it.
    try:
        running = _running_seat_ids()
    except (click.ClickException, OSError, ValueError) as exc:
        click.echo(f"Roster cleanup skipped: could not list the running seats ({exc}).")
        return
    drop_offline_worker_rows(_compose_command, live_ids=lambda: running)


def _running_seat_ids() -> List[str]:
    """Seat ids running on this Docker, and those the Firecracker host agent lists (raises when it cannot)."""
    ids = [row["seat_id"] for row in _seat_containers(running_only=True) if row["seat_id"]]
    if resolve_worker_backend(None) == "firecracker":
        ids += list_running_seat_ids()
    return ids


def _split_templates(services: Sequence[str]) -> tuple[List[str], List[str]]:
    """``services`` as (seat templates, other Compose services)."""
    templates = [s for s in services if s in SEAT_TEMPLATE_SERVICES]
    return templates, [s for s in services if s not in SEAT_TEMPLATE_SERVICES]


# A tenant's own Valkey seat: data, not checkout code; only the platform puts it to sleep.
TENANT_VALKEY_ROLE = "valkey"


def _compose_project_name() -> str:
    """This stack's Compose project: ``COMPOSE_PROJECT_NAME``, else the compose file's top-level ``name``; "" when neither."""
    explicit = os.environ.get("COMPOSE_PROJECT_NAME", "").strip()
    if explicit:
        return explicit
    compose_file = find_compose_file()
    if compose_file is None:
        return ""
    try:
        text = compose_file.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        match = re.match(r"^name:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?\s*$", line)
        if match:
            return match.group(1)
    return ""


def _ours(stack: str, project: str) -> bool:
    """Whether a seat labelled ``stack`` is this stack's: its own, or one minted without the label.

    When this stack's project cannot be told, a labelled seat is left alone,
    since it may be another stack's.
    """
    stack = (stack or "").strip()
    return not stack or (bool(project) and stack == project)


def _seat_containers(*, running_only: bool = False, tenant: str = "", role: str = "",
                     seat_id: str = "") -> List[dict]:
    """This stack's seat containers (label ``motet.seat.role``), newest first: name, seat id, role, tenant, state.

    Another stack's seats on the same daemon (their ``motet.seat.stack``
    names another Compose project) are not listed.
    """
    filters = ["--filter", f"label={SEAT_LABEL_ROLE}"]
    if tenant:
        filters += ["--filter", f"label={SEAT_LABEL_TENANT}={tenant}"]
    if role:
        filters += ["--filter", f"label={SEAT_LABEL_ROLE}={role}"]
    if seat_id:
        filters += ["--filter", f"label={SEAT_LABEL_ID}={seat_id}"]
    fmt = "\t".join(["{{.Names}}", f'{{{{.Label "{SEAT_LABEL_ID}"}}}}', f'{{{{.Label "{SEAT_LABEL_ROLE}"}}}}',
                     f'{{{{.Label "{SEAT_LABEL_TENANT}"}}}}', "{{.State}}", "{{.Status}}",
                     f'{{{{.Label "{SEAT_LABEL_STACK}"}}}}'])
    result = subprocess.run(
        _docker_command(["ps", *([] if running_only else ["-a"]), *filters, "--format", fmt]),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    project = _compose_project_name()
    rows = []
    for line in (result.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 6:
            row = dict(zip(("name", "seat_id", "role", "tenant", "state", "status"), parts))
            row["stack"] = parts[6].strip() if len(parts) > 6 else ""
            if _ours(row["stack"], project):
                rows.append(row)
    return rows


def _stop_running_seats() -> int:
    """``docker stop`` this stack's running seat containers; the next ensure re-mints each with the checkout's code.

    Not ``docker restart``: a stopping seat retires itself and its vault
    lease ends, so a restarted container would come back with a dead
    credential. A stopped seat is re-minted with a fresh lease when it is
    next needed (the seeded tenant's at once, when warmed). A readiness row
    a stopped seat leaves behind is a ghost (a minted seat's stamp, a
    container not running), so the warm passes it over and mints a seat. A
    tenant's own Valkey (role ``valkey``) is left running: it holds the
    tenant's data, runs no checkout code, and only the platform may put it
    to sleep.
    """
    names = [row["name"] for row in _seat_containers(running_only=True) if row["role"] != TENANT_VALKEY_ROLE]
    if not names:
        return 0
    cmd = _docker_command(["stop", *names])
    click.echo(f"$ {' '.join(cmd)}")
    _run_or_fail(cmd)
    return len(names)


def _wait_for_platform(timeout_seconds: float) -> bool:
    """True once a platform member's role record is fresh (the platform takes seat requests)."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            if live_platform_members(lambda args: compose_redis_query(_compose_command, args)):
                return True
        except (RuntimeError, ValueError, OSError):
            pass  # Valkey or the platform is still starting: ask again
        if time.monotonic() >= deadline:
            return False
        time.sleep(3)


def _warm_tenants(tenants: Sequence[str]) -> None:
    """Ensure each tenant's seats from the platform container; a failure is reported, not raised."""
    if not tenants:
        return
    click.echo(f"Warming {', '.join(tenants)}: waiting for the platform worker...")
    if not _wait_for_platform(WARM_PLATFORM_WAIT_SECONDS):
        click.echo(
            f"⚠️ The platform worker did not come up within {WARM_PLATFORM_WAIT_SECONDS}s; not warming. "
            "The first request wakes the tenant's seats instead."
        )
        return
    cmd = _compose_command(["exec", "-T", "platform", "python", "-m", "motet.core.distributed.seats.warm", *tenants])
    click.echo(f"$ {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    lines = [ln for ln in (result.stdout or "").splitlines() if ln.startswith(("SEAT_WARM_OK", "SEAT_WARM_FAILED"))]
    for line in lines:
        click.echo(f"  {line}")
    if result.returncode != 0:
        detail = "" if lines else (result.stderr or result.stdout or "").strip()[-500:]
        click.echo(f"⚠️ Warming did not finish{': ' + detail if detail else ''}. "
                   "The first request wakes the tenant's seats instead.")


def _run_or_fail(cmd: List[str], stream: bool = False) -> str:
    """Run command and raise ClickException on failure.

    When stream=True, stdout/stderr are not captured so progress (e.g. build output)
    is shown live. On failure a generic message is raised; the user already saw the output.
    """
    if stream:
        result = subprocess.run(cmd, check=False)
        if result.returncode != 0:
            raise click.ClickException(
                "Docker Compose failed (see output above)."
            )
        return ""
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "unknown error").strip()
        raise click.ClickException(details)
    return (result.stdout or "").strip()


def _workers_readiness_summary(
    api_url: str,
    *,
    redis_cli: Optional[Callable[[Sequence[str]], str]] = None,
) -> str:
    """Return a one-line readiness summary for local status/doctor.

    Worker counts come from the readiness API. The platform is a role, not
    a tenant field: it is present while a platform member's status row in
    ``motet:platform:members`` is fresh (read from the Compose Valkey), so
    the answer does not depend on who the CLI is signed in as.
    """
    base = normalize_base_url(api_url)
    try:
        resp = api_request(
            "GET",
            f"{base}/api/v1/workers/readiness",
            headers=get_api_headers(),
            timeout=10,
        )
        payload = resp.json()
    except Exception as e:  # surfaced as warning text for status UX
        hint = ""
        if "404" in str(e):
            hint = " (check API logs for 'Failed to load API v1 routers'; ensure motet-api container started without import errors)"
        return f"workers readiness unavailable ({e}){hint}"

    stats = payload.get("system_stats", {}) if isinstance(payload, dict) else {}
    workers = payload.get("workers", {}) if isinstance(payload, dict) else {}
    total = stats.get("total_workers", len(workers) if isinstance(workers, dict) else 0)
    ready = stats.get("ready_workers", 0)
    runner = redis_cli or (lambda args: compose_redis_query(_compose_command, args))
    try:
        members = live_platform_members(runner)
        platform = f"present ({', '.join(members)})" if members else "missing"
    except Exception as e:  # surfaced as warning text for status UX
        platform = f"unknown (could not read motet:platform:members: {e})"
    return f"workers ready {ready}/{total}; platform worker {platform}"


def _compose_ps_services(raw: str) -> List[dict]:
    """Services in ``docker compose ps --format json`` output.

    Compose prints one JSON object per line; some versions print a single
    JSON array instead. Lines that are not JSON objects are skipped.
    """
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            rows = json.loads(text)
        except ValueError:
            rows = []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    services: List[dict] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            services.append(row)
    return services


def _open_url(url: str) -> None:
    """Open URL in default browser across supported platforms."""
    system = platform.system().lower()
    if system == "darwin":
        cmd = ["open", url]
    elif system == "windows":
        cmd = ["cmd", "/c", "start", "", url]
    else:
        cmd = ["xdg-open", url]

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "unknown error").strip()
        raise click.ClickException(f"Failed to open browser for {url}: {details}")


def _wait_for_manage_ready(api_url: str, timeout_seconds: int) -> None:
    """Wait until API health endpoint is reachable or timeout expires."""
    base = normalize_base_url(api_url)
    deadline = time.time() + max(timeout_seconds, 1)
    last_error: str = ""

    while time.time() < deadline:
        try:
            api_request(
                "GET",
                f"{base}/health",
                headers=get_api_headers(),
                timeout=3,
            )
            return
        except Exception as e:
            last_error = str(e)
            time.sleep(1.0)

    raise click.ClickException(
        f"Timed out waiting for API health at {base}/health ({timeout_seconds}s). Last error: {last_error}"
    )


@click.group("local")
def local_group() -> None:
    """Manage the local distributed Docker stack."""
    pass


def _worker_backend_options(func):
    """Shared --worker-backend for up and recreate."""
    func = click.option(
        "--worker-backend",
        type=click.Choice(WORKER_BACKENDS, case_sensitive=False),
        default=None,
        help=(
            "Lifecycle backend for platform. Default: persisted "
            "`local mode` (lima → firecracker, docker → docker). "
            "firecracker uses the same MOTET_LIFECYCLE_BACKEND path "
            "as a KVM deploy."
        ),
    )(func)
    return func


@local_group.command("mode")
@click.argument("mode", required=False, type=click.Choice(LOCAL_MODES, case_sensitive=False))
def mode_cmd(mode: Optional[str]) -> None:
    """Persist where the local stack runs: docker (this machine) or lima.

    lima uses Firecracker seats and runs Compose inside the Lima VM.
    docker is ordinary Compose workers on this Docker. Later local
    up / down / status follow the saved mode unless --worker-backend
    is set.
    """
    if mode is None:
        current = resolved_local_mode()
        click.echo(
            f"local mode: {current} "
            f"(lifecycle {backend_for_mode(current)})"
        )
        return
    name = mode.strip().lower()
    set_cli_config_value("local_mode", name)
    click.echo(
        f"Saved local mode: {name} "
        f"(lifecycle {backend_for_mode(name)}). "
        "Run motet local up."
    )


@local_group.command("up")
@click.option(
    "--build",
    is_flag=True,
    default=False,
    help="Rebuild Motet images from this tree. Default is pull-first from MOTET_IMAGE_REGISTRY.",
)
@click.option("--profile", "profiles", multiple=True, help="Compose profile(s) to enable.")
@click.option(
    "--warm/--no-warm",
    default=True,
    help="Ensure the seeded tenant's seats once the platform serves (default: --warm).",
)
@click.option(
    "--warm-tenant",
    "warm_tenants",
    multiple=True,
    help=f"Tenant to warm (repeatable; default: {', '.join(DEFAULT_WARM_TENANTS)}).",
)
@_worker_backend_options
def up_cmd(
    build: bool,
    profiles: tuple[str, ...],
    warm: bool,
    warm_tenants: tuple[str, ...],
    worker_backend: Optional[str],
) -> None:
    """Start the local stack (pull published images; --build rebuilds from source).

    On a pre-release version the images are built from this tree, and are
    rebuilt when the requirements or image Dockerfiles changed since the
    last local build. The seat templates are created and left stopped; the
    seeded tenant's seats are then ensured unless --no-warm.
    """
    _ensure_local_tls_certs()
    if _ensure_device_relay_cert():
        click.echo(DEVICE_RELAY_CERT_REPLACED_NOTE)
    root = _get_compose_file().parent
    if not build and _prerelease_rebuild_needed(root):
        click.echo("Pre-release images: locked dependencies or image recipes changed since the last local build; rebuilding.")
        build = True
    backend = resolve_worker_backend(worker_backend)
    apply_worker_backend(backend)
    _ensure_bind_env(root, backend)
    args: List[str] = ["up", "-d"]
    if build:
        args.append("--build")
    for profile in profiles:
        args.extend(["--profile", profile])
    cmd = _compose_command(args)
    click.echo(f"$ {' '.join(cmd)}")
    _run_or_fail(cmd, stream=True)
    _create_seat_templates(build=build)
    if build:
        _record_image_inputs(root)
    _publish_operator_mcp_servers(_build_operator_mcp_images(root))
    if compose_in_lima():
        print_lima_compose_notes()
    if warm:
        _warm_tenants(list(warm_tenants) or list(DEFAULT_WARM_TENANTS))


# The local stack's test MCP servers (weather, everything_http_test, changing_tools_test) go to its bench tenant.
LOCAL_MCP_TEST_TENANTS = "acme"


def _operator_mcp_images(root: Path) -> List[tuple[str, str, str]]:
    """``(server id, image, Dockerfile)`` of each catalog server built from a Dockerfile; "" when this tree lacks it."""
    catalog = root / "config" / "operator_mcp_servers.yaml"
    if not catalog.is_file():
        return []
    out = []
    for entry in (yaml.safe_load(catalog.read_text(encoding="utf-8")) or {}).get("services") or []:
        recipe = entry.get("x-build") or {}
        dockerfile = str(recipe.get("dockerfile") or "")
        if dockerfile and entry.get("exec_image"):
            out.append((str(entry["service_id"]), str(entry["exec_image"]),
                        dockerfile if (root / dockerfile).is_file() else ""))
    return out


def _build_operator_mcp_images(root: Path) -> dict[str, str]:
    """Build the catalog servers' images this engine lacks, together; ``{server id: why it has none}``.

    A server whose Dockerfile is not in this tree is left out: its publish
    would only be refused. A build that fails is reported and the rest go on.
    """
    missing: dict[str, str] = {}
    builds = []
    tree = str(Path(lima_compose_file()).parent) if compose_in_lima() else str(root)
    for server_id, image, dockerfile in _operator_mcp_images(root):
        have = subprocess.run(_docker_command(["image", "inspect", "--format", "{{.Id}}", image]),
                              capture_output=True, text=True, check=False)
        if have.returncode == 0:
            continue
        if not dockerfile:
            missing[server_id] = "its image is built from source this copy of Motet does not include"
            continue
        builds.append((server_id, _docker_command(["build", "-q", "-t", image, "-f", f"{tree}/{dockerfile}", tree])))
    if not builds:
        return missing
    click.echo(f"Building the sample MCP servers' images ({', '.join(b[0] for b in builds)}): "
               "the first time only, and it can take a few minutes...")
    running = []
    for server_id, cmd in builds:
        # A file, not a pipe: a build that says a lot never waits for a reader.
        said = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
        running.append((server_id, subprocess.Popen(cmd, stdout=said, stderr=subprocess.STDOUT), said))
    for server_id, proc, said in running:
        with said:
            if proc.wait() != 0:
                said.seek(0)
                missing[server_id] = f"its image did not build: {said.read().strip()[-400:]}"
    return missing


def _publish_operator_mcp_servers(no_image: Optional[dict[str, str]] = None) -> None:
    """Publish the catalog file's MCP servers as mcp bundles in the platform container, as a deploy does.

    Best effort: a server without an image (``no_image`` says why) is
    reported and the rest are published; the stack is up either way.
    """
    cmd = _compose_command(["exec", "-T", "platform", "python", "-m", "motet.core.bundles.operator_mcp",
                            "--test-tenants", LOCAL_MCP_TEST_TENANTS])
    click.echo("Publishing the operator's MCP servers as mcp bundles...")
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    report = next((line.split(" ", 1)[1] for line in reversed((proc.stdout or "").splitlines())
                   if line.startswith("OPERATOR_MCP_REPORT ")), "")
    if not report:
        click.echo(f"  The operator's MCP servers were not published (exit {proc.returncode}): "
                   f"{(proc.stderr or proc.stdout or '').strip()[-400:]}")
        return
    for server_id, outcome in sorted(json.loads(report).items()):
        why = (no_image or {}).get(server_id) or outcome.get("error")
        click.echo(f"  {server_id}: {outcome.get('status') or 'not published: ' + str(why)}")


@local_group.command("down")
@click.option("--volumes", is_flag=True, default=False, help="Also remove named volumes.")
@click.option(
    "--remove-orphans/--no-remove-orphans",
    default=True,
    help="Remove orphan containers (default: enabled).",
)
@click.option(
    "--mcp-docker-cleanup/--no-mcp-docker-cleanup",
    default=True,
    show_default=True,
    help=(
        "After compose down, docker rm -f this stack's seat containers "
        "(the platform worker starts them; Compose does not)."
    ),
)
@click.option(
    "--fc-seat-cleanup/--no-fc-seat-cleanup",
    default=True,
    show_default=True,
    help=(
        "If the Firecracker host agent is reachable, stop running seats "
        "before compose down. Does not hibernate or stop the agent."
    ),
)
def down_cmd(
    volumes: bool,
    remove_orphans: bool,
    mcp_docker_cleanup: bool,
    fc_seat_cleanup: bool,
) -> None:
    """Stop local distributed stack."""
    if fc_seat_cleanup:
        cleanup_firecracker_seats()
    # The profile, so the seat templates go with the stack.
    args: List[str] = ["--profile", SEAT_TEMPLATE_PROFILE, "down"]
    if remove_orphans:
        args.append("--remove-orphans")
    if volumes:
        args.append("-v")
    cmd = _compose_command(args)
    click.echo(f"$ {' '.join(cmd)}")
    _run_or_fail(cmd, stream=True)
    if mcp_docker_cleanup:
        seats = _cleanup_motet_seat_containers()
        if seats:
            click.echo(
                f"Removed {seats} of this stack's seat container(s) "
                "(labels motet.seat.role and motet.seat.gate); these are not managed by Compose."
            )


@local_group.command("recreate")
@click.option(
    "--build",
    is_flag=True,
    default=False,
    help="Rebuild Motet images from this tree. Default is pull-first from MOTET_IMAGE_REGISTRY.",
)
@click.option("--profile", "profiles", multiple=True, help="Compose profile(s) to enable.")
@_worker_backend_options
@click.argument("services", nargs=-1)
def recreate_cmd(
    build: bool,
    profiles: tuple[str, ...],
    worker_backend: Optional[str],
    services: tuple[str, ...],
) -> None:
    """Force-recreate containers in a single pass (faster than down+up).

    Optionally specify SERVICE names to recreate only those services. A seat
    template is recreated stopped; seats already made from it keep their
    container until they are re-minted.
    """
    _ensure_local_tls_certs()
    if _ensure_device_relay_cert():
        click.echo(DEVICE_RELAY_CERT_REPLACED_NOTE if services and "device-relay" not in services
                   else DEVICE_RELAY_CERT_REREGISTER_NOTE)
    root = _get_compose_file().parent
    if not build and not services and _prerelease_rebuild_needed(root):
        click.echo("Pre-release images: locked dependencies or image recipes changed since the last local build; rebuilding.")
        build = True
    backend = resolve_worker_backend(worker_backend)
    apply_worker_backend(backend)
    _ensure_bind_env(root, backend)
    templates, others = _split_templates(services)
    if others or not services:
        args: List[str] = ["up", "-d", "--force-recreate", "--remove-orphans"]
        if build:
            args.append("--build")
        for profile in profiles:
            args.extend(["--profile", profile])
        args.extend(others)
        cmd = _compose_command(args)
        click.echo(f"$ {' '.join(cmd)}")
        _run_or_fail(cmd, stream=True)
    if templates or not services:
        _create_seat_templates(build=build, force_recreate=True, services=templates or SEAT_TEMPLATE_SERVICES)
    if build and not services:  # a partial rebuild does not stand for the whole stack
        _record_image_inputs(root)
    if compose_in_lima():
        print_lima_compose_notes()


@local_group.command("restart")
@click.option(
    "--warm/--no-warm",
    default=True,
    help="After stopping the seats, ensure the seeded tenant's again (default: --warm).",
)
@click.argument("services", nargs=-1)
def restart_cmd(services: tuple[str, ...], warm: bool) -> None:
    """Restart running containers in-place without recreating them.

    Sends stop+start to the specified services. With none given, restarts
    every running Compose service and stops every running seat (the next
    request, or the warm-up here, re-mints it), so all of them reload the
    checkout's code. Does not pick up image or config changes (``local
    recreate`` does). The seat templates never run and are skipped.
    """
    templates, others = _split_templates(services)
    if templates:
        click.echo(f"Skipping {', '.join(templates)}: seat templates never run (local recreate updates them).")
        if not others:
            return
    cmd = _compose_command(["restart", *others])
    click.echo(f"$ {' '.join(cmd)}")
    output = _run_or_fail(cmd)
    if output:
        click.echo(output)
    if not services:
        stopped = _stop_running_seats()
        if stopped:
            click.echo(f"Stopped {stopped} seat container(s); each is re-minted when next needed.")
        if warm:
            _warm_tenants(list(DEFAULT_WARM_TENANTS))


@local_group.command("status")
@api_url_option()
def status_cmd(api_url: str) -> None:
    """Show container status, the tenants' seats and the workers readiness summary."""
    cmd = _compose_command(["ps"])
    click.echo(f"$ {' '.join(cmd)}")
    output = _run_or_fail(cmd)
    if output:
        click.echo(output)
    click.echo("")
    seats = [row for row in _seat_containers() if row["role"] != BUNDLE_PROCESS_ROLE]
    if seats:
        click.echo("Seats:")
        for row in sorted(seats, key=lambda r: (r["tenant"], r["role"], r["seat_id"])):
            click.echo(f"  {row['tenant']:<16} {row['role']:<15} {row['seat_id']:<26} {row['status']}")
    else:
        click.echo("Seats: none (a tenant's first request makes them)")
    click.echo("")
    click.echo(f"Readiness: {_workers_readiness_summary(api_url)}")


@local_group.command("logs")
@click.argument("service", required=False)
@click.option("--follow", is_flag=True, default=False, help="Follow logs.")
@click.option("--tail", default=200, show_default=True, type=int, help="Number of lines to show.")
@click.option("--tenant", default="", help="Show a tenant's seat logs instead of a Compose service's.")
@click.option("--role", default="", help="With --tenant: the seat role (worker, mcp_server, media, bundle, ...).")
@click.option("--seat", "seat_id", default="", help="One seat by id (core_…, mcp_…, ...).")
def logs_cmd(service: str | None, follow: bool, tail: int, tenant: str, role: str, seat_id: str) -> None:
    """Show stack logs for all services or one service, or a tenant's seats (--tenant, --role, --seat)."""
    if tenant or role or seat_id:
        _seat_logs(tenant=tenant, role=role, seat_id=seat_id, follow=follow, tail=tail)
        return
    args: List[str] = ["logs", "--tail", str(max(tail, 0))]
    if follow:
        args.append("--follow")
    if service:
        args.append(service)
    cmd = _compose_command(args)
    click.echo(f"$ {' '.join(cmd)}")
    # Intentionally stream in foreground for logs UX.
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        raise click.ClickException(f"Logs command failed with exit code {proc.returncode}")


def _seat_logs(*, tenant: str, role: str, seat_id: str, follow: bool, tail: int) -> None:
    """``docker logs`` of the matching seat containers; following needs exactly one."""
    rows = _seat_containers(tenant=tenant, role=role, seat_id=seat_id)
    if not rows:
        raise click.ClickException("No seat container matches (motet local status lists them).")
    if follow and len(rows) > 1:
        names = ", ".join(f"{r['seat_id']} ({r['role']})" for r in rows)
        raise click.ClickException(f"--follow needs one seat; these match: {names}. Narrow with --role or --seat.")
    for row in rows:
        if len(rows) > 1:
            click.echo(f"==> {row['seat_id']} ({row['role']}, {row['tenant']}, {row['state']}) <==")
        cmd = _docker_command(["logs", "--tail", str(max(tail, 0)), *(["--follow"] if follow else []), row["name"]])
        proc = subprocess.run(cmd, check=False)
        if proc.returncode != 0:
            raise click.ClickException(f"docker logs {row['name']} failed with exit code {proc.returncode}")


@local_group.command("doctor")
@api_url_option()
def doctor_cmd(api_url: str) -> None:
    """Validate Docker/compose availability and workers readiness."""
    click.echo("Motet local doctor")
    click.echo(f"  Mode: {resolved_local_mode()} (lifecycle {resolve_worker_backend(None)})")
    if compose_in_lima():
        click.echo("  Compose: Lima VM")
    click.echo("")

    # Docker daemon reachability
    docker_info = subprocess.run(
        _docker_command(["info"]),
        capture_output=True,
        text=True,
        check=False,
    )
    if docker_info.returncode != 0:
        details = (docker_info.stderr or docker_info.stdout or "unknown error").strip()
        raise click.ClickException(f"Docker daemon unavailable: {details}")
    click.echo("  OK: Docker daemon reachable")

    # Compose availability + stack visibility
    ps_cmd = _compose_command(["ps", "--format", "json"])
    result = subprocess.run(
        ps_cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "unknown error").strip()
        raise click.ClickException(f"Compose stack check failed: {details}")

    count = len(_compose_ps_services(result.stdout or ""))
    click.echo(f"  OK: Compose stack query succeeded ({count} services listed)")
    click.echo(f"  Readiness: {_workers_readiness_summary(api_url)}")


@local_group.command("manage")
@click.option(
    "--url",
    default="http://localhost:8000/manage",
    show_default=True,
    help="Manage UI URL to open.",
)
@click.option(
    "--wait/--no-wait",
    default=False,
    help="Wait for API health before opening browser.",
)
@click.option(
    "--timeout",
    default=60,
    show_default=True,
    type=int,
    help="Seconds to wait when --wait is enabled.",
)
@click.option(
    "--print-only",
    is_flag=True,
    default=False,
    help="Only print the URL; do not open browser.",
)
@api_url_option()
def manage_cmd(url: str, wait: bool, timeout: int, print_only: bool, api_url: str) -> None:
    """Open the local manage UI in a browser."""
    click.echo(f"Manage UI: {url}")
    if print_only:
        return

    if wait:
        click.echo(f"Waiting for API health (timeout={timeout}s)...")
        _wait_for_manage_ready(api_url, timeout)

    _open_url(url)
    click.echo("Opened browser.")


__all__ = ["local_group"]

