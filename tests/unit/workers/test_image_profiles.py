"""
Motet - Image Profile Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Keeps each image carrying only its own dependency group, without building
    images. Each test runs an image's startup path in a subprocess where every
    installed distribution outside that group raises ModuleNotFoundError on
    import, as it would in the image:

    - worker-base (``base``): ``motet.core.workers.boot_check`` (seat
      preload, stack warm-up, a code-free bundle load and the command and
      tool proxies a worker registers from descriptors), and the bundle
      seat's guest role and wake step, and the S3 artifact transport a
      seat serves artifact puts with (a hosted bundle's upcall included)
    - seat-runtime (``seat-runtime``): the MCP server, workspace and Valkey
      seat roles with their preloads, the stream link and its proxy, the
      in-seat HTTP server and the remote bridge
    - platform worker (``core``): the boot check plus its deploy, image
      build and lifecycle modules, and the KMS client it signs boot
      manifests with (built, so its import inside the function runs); the
      LLM SDKs stay in the standard worker
    - API (``api``): the FastAPI app and artifact preparation registration
    - scheduler (``scheduler``): the Taskiq scheduler and schedule tasks
    - Valkey gateway (``base``, it runs from worker-base): the server, auth,
      rules and the registries auth reads

    A package an image imports but only gets through another package's
    dependencies (cryptography through pdfminer, requests through
    workspace-mcp) fails here, not in a deployed container.

Dependencies:
    - pytest: test runner
    - docker/locked/<group>.txt: the distributions each image may import
    - motet.core.workers.boot_check: the worker boot path

Usage:
    pytest tests/unit/workers/test_image_profiles.py -q

Notes:
    - Optional imports that a library guards (httpx's CLI extras, structlog's
      rich renderer) see the same ImportError they see in the image.
    - ``motet_sdk`` is allowed: every runtime target installs this tree's
      SDK (``pip install --no-deps /app/motet-sdk``), and the probe imports
      it from the checkout.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Sequence

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCKED = REPO_ROOT / "docker" / "locked"

# Runs in the subprocess: argv[1] is the allowed distributions, argv[2] the
# Python to execute once the blocker is installed.
_PROBE = r'''
import importlib.abc, importlib.metadata as md, sys
allowed = set(sys.argv[1].split(","))
owners = md.packages_distributions()
norm = lambda n: n.lower().replace("_", "-").replace(".", "-")
class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        top = name.split(".")[0]
        if top in sys.stdlib_module_names or top == "motet":
            return None
        dists = {norm(d) for d in owners.get(top, [])}
        if dists and not dists & allowed:
            raise ModuleNotFoundError(f"No module named {name!r} (outside the image's group)", name=name)
        return None
sys.meta_path.insert(0, Blocker())
exec(sys.argv[2])
print("PROFILE_OK")
'''

BOOT_CHECK = (
    "from motet.core.workers.boot_check import run_boot_check\n"
    "report = run_boot_check()\n"
    "assert report['bundle'] == {'workflows': ['bootcheck.echo'], 'commands': ['bootcheck.echo'],"
    " 'tools': ['bootcheck.echo_tool']}, report\n"
)


# Built from this tree and installed with --no-deps by the images (not in docker/locked/*.txt).
LOCAL_PACKAGES = {"motet-sdk", "motet-resp"}


def _allowed(group: str) -> set[str]:
    names = re.findall(r"^([A-Za-z0-9._-]+)==", (LOCKED / f"{group}.txt").read_text(), flags=re.MULTILINE)
    return {n.lower().replace("_", "-").replace(".", "-") for n in names}


def _imports(modules: Sequence[str]) -> str:
    return "".join(f"import {m}\n" for m in modules)


def _assert_runs(group: str, code: str) -> None:
    # The images install this tree's SDK, so the probe imports it from the checkout too.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(REPO_ROOT), str(REPO_ROOT / "motet-sdk" / "src"))),
           "MOTET_WORKER_POOL": "asyncio",
           "MOTET_ALLOW_EPHEMERAL_MASTER_KEY": "true"}
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, ",".join(sorted(_allowed(group) | LOCAL_PACKAGES)), code],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=170,
    )
    tail = (proc.stdout + proc.stderr)[-4000:]
    assert proc.returncode == 0 and "PROFILE_OK" in proc.stdout, tail


def test_base_lock_holds_the_boot_path_and_not_the_http_or_llm_stack() -> None:
    allowed = _allowed("base")
    assert {"taskiq", "taskiq-redis", "redis", "pydantic", "structlog", "httpx", "cryptography"} <= allowed
    for heavy in ("fastapi", "starlette", "uvicorn", "croniter", "openai", "anthropic", "google-genai", "mcp",
                  "psycopg", "valkey-glide", "grpcio", "rich", "click", "playwright", "numpy", "boto3"):
        assert heavy not in allowed, heavy


def test_core_lock_leaves_the_llm_sdks_to_the_standard_worker() -> None:
    core = _allowed("core")
    for sdk in ("openai", "anthropic", "google-genai", "mcp", "playwright", "valkey-glide"):
        assert sdk not in core, sdk


@pytest.mark.timeout(180)
def test_worker_boots_with_only_the_base_group() -> None:
    _assert_runs("base", BOOT_CHECK)


@pytest.mark.timeout(180)
def test_a_bundle_seats_wake_path_runs_with_only_the_base_group() -> None:
    """The bundle seat golden is worker-base: its guest role and wake step import nothing more."""
    _assert_runs("base", _imports((
        "motet.core.seat.roles",
        "motet.core.seat.worker",
        "motet.core.seat.bundle",
        "motet.core.seat.workspace",
        "motet.core.bundles.lifecycle_hooks",
        "motet.core.security.user_grants",
    )) + "import jwt\n")


@pytest.mark.timeout(180)
def test_a_seat_builds_the_s3_artifact_transport_with_only_the_base_group() -> None:
    """Bundle and core seats run worker-base; on an S3-backed stack every artifact put goes through obstore."""
    _assert_runs("base", _imports((
        "motet.core.artifacts.s3_artifact_store",
        "motet.core.artifacts.seat_credentials",
    )) + (
        "from types import SimpleNamespace\n"
        "from motet.core.artifacts.s3_transport import ObstoreS3Transport\n"
        "for source, key in (('seat_lease', None), ('default', 'AKIAEXAMPLE')):\n"
        "    cfg = SimpleNamespace(artifact_store_s3_region='us-east-1',\n"
        "        artifact_store_s3_endpoint_url='http://127.0.0.1:1', artifact_store_s3_access_key_id=key,\n"
        "        artifact_store_s3_secret_access_key=key and 'secret', artifact_store_s3_force_path_style=True,\n"
        "        artifact_store_s3_use_ssl=False, artifact_store_s3_credential_source=source)\n"
        "    ObstoreS3Transport.from_config(cfg, 'motet-artifacts')\n"
    ))


@pytest.mark.timeout(180)
@pytest.mark.timeout(180)
def test_the_seat_runtime_roles_run_with_only_the_seat_runtime_group() -> None:
    """MCP server, workspace and Valkey seats start from ``seat-runtime``: their guest roles, their preloads, the
    stream link with its proxy, the in-seat HTTP server and the remote bridge import nothing outside its group."""
    _assert_runs("seat-runtime", _imports((
        "motet.core.seat.roles",
        "motet.core.seat.entry",
        "motet.core.seat.mcp_server",
        "motet.core.seat.mcp_stream_link",
        "motet.core.seat.mcp_http_child",
        "motet.core.seat.workspace",
        "motet.core.seat.workspace_server",
        "motet.core.seat.valkey",
        "motet.core.mcp.proxy.proxy",
        "motet.core.mcp.remote_bridge",
        "motet.core.mcp.transports.streamable_http",
        "motet.core.security.seat_vault_client",
        "motet.core.artifacts.seat_credentials",
    )) + (
        "from motet.core.seat import roles\n"
        "roles._mcp_server_preload()\n"
        "roles._workspace_preload()\n"
        "roles._valkey_preload()\n"
        "import aiohttp, httpx, yaml\n"
    ))


def test_platform_worker_runs_with_only_the_core_group() -> None:
    _assert_runs("core", BOOT_CHECK + _imports((
        "motet.core.bundles.deploy",
        "motet.core.bundles.bundle_image_build",
        "motet.core.workers.worker_boot",
        "motet.core.commands.builtin.worker_lifecycle",
        "motet.core.distributed.seats.backends_fleet",
        "motet.core.models.endpoint_store",
    )) + "import jwt\n")


@pytest.mark.timeout(180)
def test_the_platform_builds_its_boot_signing_client_with_only_the_core_group() -> None:
    # The client is built inside the function that signs, so importing the module proves nothing: build it.
    _assert_runs("core", (
        "from types import SimpleNamespace\n"
        "from motet.core.security.boot_signing import _kms_client\n"
        "client = _kms_client(SimpleNamespace(boot_signing_aws_access_key_id='AKID',"
        " boot_signing_aws_secret_access_key='secret', boot_signing_region='us-east-1',"
        " artifact_store_s3_region=None))\n"
        "assert client.meta.service_model.service_name == 'kms', client\n"
    ))


@pytest.mark.timeout(180)
def test_api_starts_with_only_the_api_group() -> None:
    """A package the API gets only through another's dependencies fails here (cryptography via pdfminer)."""
    _assert_runs("api", _imports(("motet.interfaces.http", "motet.core.models.registry")) + (
        # Run at startup, inside a function: importing the app does not reach it.
        "from motet.core.models.endpoint_store import check_operator_settings\n"
        "check_operator_settings()\n"
        "from motet.core.artifacts.preparation.strategies import ensure_builtin_prep_tools_registered\n"
        "ensure_builtin_prep_tools_registered()\n"
    ))


@pytest.mark.timeout(180)
def test_scheduler_starts_with_only_the_scheduler_group() -> None:
    _assert_runs("scheduler", _imports(("motet.core.workers.taskiq_app", "motet.core.workers.schedule_tasks")))


@pytest.mark.timeout(180)
def test_valkey_gateway_runs_with_only_the_base_group() -> None:
    """The gateway runs from the worker-base image on every host."""
    _assert_runs("base", _imports((
        "motet.core.valkey_gateway.__main__",
        "motet.core.valkey_gateway.server",
        "motet.core.valkey_gateway.auth",
        "motet.core.distributed.seats.registry",
        "motet.core.distributed.worker_readiness",
        "motet.core.tenancy.tenant_domains",
    )) + (
        # The framers are compiled (motet-resp) and imported when first made; the loop is uvloop's.
        "from motet.core.valkey_gateway import resp\n"
        "resp.reply_parser(); resp.command_parser()\n"
        "import uvloop\n"
        "uvloop.new_event_loop().close()\n"
    ))
