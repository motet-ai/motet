"""
Motet - The Operator's MCP Servers as mcp Bundles

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The operator's MCP servers are mcp bundles the platform publishes at
    each deploy from the catalog file (``config/operator_mcp_servers.yaml``,
    as the deploy renders it with each server's image): one bundle per
    entry, named and namespaced by its server id, its ``server.yaml`` the
    entry without ``service_id`` and ``x-build``. The catalog file is the
    source the deploy publishes from, never runtime configuration.

    Who gets each server (``operator_targeting``):

    - ``TEST_SERVERS`` (``weather``, ``everything_http_test``,
      ``changing_tools_test``): published only on a stack that names its
      test tenants (``MOTET_OPERATOR_MCP_TEST_TENANTS``, the bench tenants
      on dev stacks), and installed there.
    - Every other entry (``playwright``, ``google_workspace``, ``github``):
      published for every tenant to install from its gallery
      (``mcp.gallery``), installed for the operator tenant only. Publishing
      is not installing: an organization's admin installs one through its
      review.

    A publish that changes nothing (the same files are the same version)
    keeps its pin and its stored tool list. A server that cannot be pinned
    or listed is reported and the rest are published.

Dependencies:
    - motet.core.bundles.deploy: deploy_bundle_upload, run on the platform worker
    - motet.core.workers.command_invoker: run_on_platform, dispatching it from the deploy's script
    - motet.core.mcp.mcp_bundle: the bundle's files and the upload's zip
    - motet.core.mcp.gallery: the server's display name, the manifest's description
    - PyYAML: the catalog file

Usage:
    python -m motet.core.bundles.operator_mcp --test-tenants acme   # in the platform container, from the deploy
    plan = operator_bundles(catalog)                     # [(server id, files, tenant_ids, available_to)]

Notes:
    - Prints ``OPERATOR_MCP_REPORT {json}``: per server its deploy status or
      the error, which the deployer reads.
    - The deploy pulls each entry's image onto the platform's Docker engine
      first: the platform pins images from there and holds no registry
      credentials of its own.
    - A test tenant whose Valkey sleeps is held, woken (cause
      ``operator_mcp``) and put back to sleep around the publish; the
      deploy's report counts that wake as its own. No other tenant is woken.
    - Before it publishes, the operator's and the test tenants' Valkeys whose
      records say running while no such seat runs are started again
      (``tenant_valkeys.restart_lost_here``): a stack brought down and up
      again publishes before its platform's boot may have done it.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from typing import Any, Dict, List, Tuple

import structlog
import yaml

logger = structlog.get_logger(__name__)

TEST_SERVERS: Tuple[str, ...] = ("weather", "everything_http_test", "changing_tools_test")
ENV_TEST_TENANTS = "MOTET_OPERATOR_MCP_TEST_TENANTS"
REPORT_MARKER = "OPERATOR_MCP_REPORT"
# What a catalog entry carries that is not the server's: its id (the bundle's name) and the deploy's build recipe.
_NOT_SERVER = ("service_id", "x-build")


def test_tenants() -> List[str]:
    """The tenants a stack installs its test servers for (``MOTET_OPERATOR_MCP_TEST_TENANTS``); [] for none."""
    return [t.strip().lower() for t in (os.getenv(ENV_TEST_TENANTS) or "").split(",") if t.strip()]


def operator_targeting(server_id: str) -> Tuple[List[str], List[str]]:
    """``(tenant_ids, available_to)`` for one operator server: the tenants it is installed for and who may install it."""
    from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID

    if server_id in TEST_SERVERS:
        tenants = test_tenants()
        return tenants, tenants
    return [OPERATOR_TENANT_ID], ["*"]


def bundle_files(entry: Dict[str, Any]) -> Dict[str, bytes]:
    """One catalog entry as an mcp bundle: its manifest and ``server.yaml``."""
    from motet.core.mcp.gallery import display_name
    from motet.core.mcp.mcp_bundle import mcp_bundle_files

    server_id = str(entry.get("service_id") or "")
    # The description reads the presentation's name only: a changed description is a new version of the server.
    description = display_name(server_id, {"presentation": entry.get("presentation")})
    server = {k: v for k, v in entry.items() if k not in _NOT_SERVER}
    return mcp_bundle_files(server_id, server, version="1.0.0", description=description)


def operator_bundles(catalog: Dict[str, Any]) -> List[Tuple[str, Dict[str, bytes], List[str], List[str]]]:
    """Each catalog entry to publish: ``(server id, files, tenant_ids, available_to)``.

    A test server is left out on a stack that names no test tenants.
    """
    out: List[Tuple[str, Dict[str, bytes], List[str], List[str]]] = []
    for entry in catalog.get("services") or []:
        if not isinstance(entry, dict) or not entry.get("service_id"):
            continue
        server_id = str(entry["service_id"])
        tenant_ids, available_to = operator_targeting(server_id)
        if server_id in TEST_SERVERS and not tenant_ids:
            continue
        out.append((server_id, bundle_files(entry), tenant_ids, available_to))
    return out


# The hold on a sleeping test tenant while the deploy publishes into it (released when the publish ends).
HOLDER = "operator-mcp-publish"


def publish_operator_mcp_servers(catalog: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Publish every operator server; ``{name: {"status": ...} | {"error": ...}}``.

    The test servers are installed into the test tenants, which the deploy
    reaches on purpose: one whose Valkey sleeps is held, woken
    (``wake_cause`` ``operator_mcp``) and put back to sleep when the
    publish ends (``tenant_valkey_sleep.held_awake``). Every other tenant is
    left as it is.
    """
    from motet.core.distributed.tenant_valkey_sleep import held_awake
    from motet.core.distributed.tenant_valkeys import restart_lost_here
    from motet.core.distributed.tenant_keys import OPERATOR_TENANT_ID

    plan = operator_bundles(catalog)
    targets = sorted({t for server_id, _f, tenant_ids, _a in plan if server_id in TEST_SERVERS for t in tenant_ids})
    # A stack just brought up again may not have started these yet (the platform's boot does it too).
    restart_lost_here([OPERATOR_TENANT_ID, *targets])
    with held_awake(targets, holder=HOLDER, cause="operator_mcp"):
        return _publish(plan)


def _publish(plan: List[Tuple[str, Dict[str, bytes], List[str], List[str]]]) -> Dict[str, Dict[str, Any]]:
    from motet.core.bundles.deploy import deploy_bundle_upload
    from motet.core.bundles.deploy_models import BundleTargeting, DeployBundleUploadData
    from motet.core.mcp.mcp_bundle import bundle_zip_b64
    from motet.core.workers.command_invoker import PlatformCommandRefused, run_on_platform
    from motet.core.workers.worker_utils import PLATFORM_TARGET

    report: Dict[str, Dict[str, Any]] = {}
    for server_id, files, tenant_ids, available_to in plan:
        cmd = deploy_bundle_upload(
            task_id=str(uuid.uuid4()), conversation_id=f"operator-mcp-{server_id}", tenant_id="platform",
            data=DeployBundleUploadData(zip_b64=bundle_zip_b64(files), targeting=BundleTargeting(tenant_ids=tenant_ids),
                                        publisher="platform", available_to=available_to),
            target_worker_id=PLATFORM_TARGET, timeout_seconds=1800)
        try:
            data = run_on_platform(cmd)
        except PlatformCommandRefused as e:
            logger.error("operator_mcp_publish_refused", server_id=server_id, error=str(e))
            report[server_id] = {"error": str(e)}
            continue
        except Exception as e:
            logger.error("operator_mcp_publish_failed", server_id=server_id, error=str(e), exc_info=True)
            report[server_id] = {"error": f"{type(e).__name__}: {e}"}
            continue
        report[server_id] = {"status": data.get("deploy_status"), "bundle_version": data.get("bundle_version"),
                             "installed_for": data.get("installed_for")}
    return report


def main(argv: List[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m motet.core.bundles.operator_mcp")
    parser.add_argument("--test-tenants", default=None,
                        help=f"Comma-separated tenants the test servers are installed for (else {ENV_TEST_TENANTS})")
    args = parser.parse_args(argv)
    if args.test_tenants is not None:
        os.environ[ENV_TEST_TENANTS] = args.test_tenants
    path = os.getenv("MOTET_OPERATOR_MCP_SERVERS", "/app/config/operator_mcp_servers.yaml")
    with open(path, "r", encoding="utf-8") as handle:
        catalog = yaml.safe_load(handle) or {}
    report = publish_operator_mcp_servers(catalog)
    print(f"{REPORT_MARKER} {json.dumps(report, sort_keys=True, default=str)}", flush=True)
    return 1 if any("error" in r for r in report.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
