"""
Motet - Deploy Publish Outcome Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    What POST /api/v1/deploy/upload and POST /api/v1/deploy answer for the
    deploy command's result. A publish that produced a bundle is 202 with
    its bundle_id and status. A refusal the command raised itself
    (``BundleDeployError``: lint, the hosted rule, a hosted bundle naming
    no tenant_ids) is 422 with the reason; any other failure, and an
    answer naming no bundle, is 500 with the reason. Never a 202 with an
    empty bundle_id. Install, propagate, rollback and undeploy answer the
    same way: a refused install (a version not available to the tenant)
    is 422 with its reason, a failed command 500, never a 202
    ``propagating``.

Dependencies:
    - motet.interfaces.api.v1.deploy: _publish_outcome, deploy_upload_endpoint, and the install,
      propagate, rollback and undeploy endpoints
    - motet.core.types.Principal

Usage:
    pytest tests/unit/interfaces/api/test_deploy_publish_outcome.py -q

Notes:
    - The command is not run: ``_invoke_async`` is replaced by the envelope
      the invoker would return.
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from typing import Any, Dict

import pytest
from fastapi import HTTPException, UploadFile

from motet.core.types import Principal
from motet.interfaces.api.v1 import deploy as deploy_api

pytestmark = pytest.mark.unit

PLATFORM_ADMIN = Principal(id="motet-admin", tenant_id="operator", roles=["motet-admin"])
REFUSAL = "Bundle 'sales' is refused: it has code, which runs only in a bundle process, and this stack does not host bundles (MOTET_BUNDLE_HOSTING_ENABLED is off)"


def _completed(body: Dict[str, Any]) -> Dict[str, Any]:
    return {"status": "completed", "result": body}


def _refused(message: str = REFUSAL, details: Any = None) -> Dict[str, Any]:
    return _completed({"status": "error", "data": None,
                       "error": {"type": "BundleDeployError", "message": message, "details": details or {}}})


def test_a_publish_that_produced_a_bundle_is_its_data() -> None:
    data = {"bundle_id": "sales", "bundle_version": "v1", "deploy_status": "complete"}
    assert deploy_api._publish_outcome(_completed({"status": "success", "data": data}), operation="Publish") == data


def test_a_refusal_is_422_with_its_reason() -> None:
    with pytest.raises(HTTPException) as refused:
        deploy_api._publish_outcome(_refused(), operation="Publish")
    assert refused.value.status_code == 422 and refused.value.detail == REFUSAL


def test_a_lint_refusal_names_its_errors() -> None:
    from motet.core.bundles.deploy_models import BundleDeployError
    from motet.core.commands.distributed_responses import DistributedCommandResponseMixin

    lint = [{"file": "commands/a.py", "line": 3, "message": "bad import"}]
    # The envelope's details as the decorator builds them: the raised error's attributes.
    command = SimpleNamespace(get_command_type=lambda: "core.publish_bundle", command_id="c1",
                              distributed_context=SimpleNamespace(task_id="t1"))
    details = DistributedCommandResponseMixin._extract_error_details(
        command, BundleDeployError("Bundle lint failed", {"lint_errors": lint}))
    with pytest.raises(HTTPException) as refused:
        deploy_api._publish_outcome(_refused("Bundle lint failed", details), operation="Publish")
    assert refused.value.status_code == 422 and "commands/a.py:3 bad import" in refused.value.detail


def test_a_failure_after_the_job_started_is_500_with_its_reason() -> None:
    envelope = _completed({"status": "error", "data": None, "error": {
        "type": "CommandExecutionError", "message": "core.publish_bundle failed: build failed", "details": {}}})
    with pytest.raises(HTTPException) as failed:
        deploy_api._publish_outcome(envelope, operation="Publish")
    assert failed.value.status_code == 500 and "build failed" in failed.value.detail


def test_an_answer_that_names_no_bundle_is_never_a_success() -> None:
    with pytest.raises(HTTPException) as failed:
        deploy_api._publish_outcome(_completed({"status": "success", "data": {"bundle_id": ""}}), operation="Publish")
    assert failed.value.status_code == 500 and "no bundle" in failed.value.detail


def test_the_upload_endpoint_answers_a_refused_publish_with_422(monkeypatch) -> None:
    """dev-ovh 2026-10-12, job ceaf34d6: 202 ``publishing`` with an empty bundle_id."""
    async def _invoke(command: Any) -> Dict[str, Any]:
        return _refused()

    monkeypatch.setattr(deploy_api, "_invoke_async", _invoke)
    upload = UploadFile(file=io.BytesIO(b"PK"), filename="bundle.zip")
    with pytest.raises(HTTPException) as refused:
        asyncio.run(deploy_api.deploy_upload_endpoint(bundle=upload, targeting='{"tenant_ids": ["*"]}', publisher=None,
                                                      available_to=None, principal=PLATFORM_ADMIN))
    assert refused.value.status_code == 422 and "does not host bundles" in refused.value.detail


def test_the_upload_endpoint_answers_a_publish_with_its_bundle(monkeypatch) -> None:
    async def _invoke(command: Any) -> Dict[str, Any]:
        return _completed({"status": "success", "data": {"bundle_id": "sales", "bundle_version": "v1",
                                                         "deploy_status": "complete",
                                                         "missing_dependencies": {"acme": ["sales-tools"]}}})

    monkeypatch.setattr(deploy_api, "_invoke_async", _invoke)
    upload = UploadFile(file=io.BytesIO(b"PK"), filename="bundle.zip")
    answer = asyncio.run(deploy_api.deploy_upload_endpoint(
        bundle=upload, targeting=json.dumps({"tenant_ids": ["acme"]}), publisher=None, available_to=None,
        principal=PLATFORM_ADMIN))
    body = json.loads(answer.body)
    assert answer.status_code == 202 and body["bundle_id"] == "sales" and body["status"] == "complete"
    # A publish installs without the dependency check, so its answer names what each organization lacks.
    assert body["missing_dependencies"] == {"acme": ["sales-tools"]}
    assert body["installed_for"] == ["acme"]


NOT_AVAILABLE = "Bundle 'skills-demo' version '0.1.0' from 'platform' is not available to acme"


def _other_routes():
    """Each lifecycle route, called for acme by the platform admin."""
    return {
        "install": lambda: deploy_api.install_bundle_endpoint(
            "skills-demo", deploy_api.InstallRequest(publisher="platform"), tenant_id="acme", principal=PLATFORM_ADMIN),
        "propagate": lambda: deploy_api.propagate_bundle_endpoint("skills-demo", tenant_id="acme",
                                                                  principal=PLATFORM_ADMIN),
        "rollback": lambda: deploy_api.rollback_bundle_endpoint(
            "skills-demo", deploy_api.RollbackRequest(bundle_version="v1"), tenant_id="acme", principal=PLATFORM_ADMIN),
        "undeploy": lambda: deploy_api.undeploy_bundle_endpoint("skills-demo", tenant_id="acme", publisher=None,
                                                                with_dependents=False, principal=PLATFORM_ADMIN),
    }


@pytest.mark.parametrize("route", ["install", "propagate", "rollback", "undeploy"])
def test_a_refused_lifecycle_command_is_422_with_its_reason(monkeypatch, route: str) -> None:
    """Local stack 2026-10-28: a refused install answered 202 ``propagating`` with an empty version."""
    async def _invoke(command: Any) -> Dict[str, Any]:
        return _refused(NOT_AVAILABLE)

    monkeypatch.setattr(deploy_api, "_invoke_async", _invoke)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(_other_routes()[route]())
    assert refused.value.status_code == 422 and refused.value.detail == NOT_AVAILABLE


@pytest.mark.parametrize("route", ["install", "propagate", "rollback", "undeploy"])
def test_a_failed_lifecycle_command_is_500_with_its_reason(monkeypatch, route: str) -> None:
    async def _invoke(command: Any) -> Dict[str, Any]:
        return _completed({"status": "error", "data": None, "error": {
            "type": "CommandExecutionError", "message": "workers unreachable", "details": {}}})

    monkeypatch.setattr(deploy_api, "_invoke_async", _invoke)
    with pytest.raises(HTTPException) as failed:
        asyncio.run(_other_routes()[route]())
    assert failed.value.status_code == 500 and "workers unreachable" in failed.value.detail


def test_an_install_that_ran_is_202_with_its_version(monkeypatch) -> None:
    async def _invoke(command: Any) -> Dict[str, Any]:
        return _completed({"status": "success", "data": {"bundle_version": "v2", "manifest_version": "0.2.0",
                                                         "publisher": "platform", "deploy_status": "complete",
                                                         "acked_workers": ["core_worker1"]}})

    monkeypatch.setattr(deploy_api, "_invoke_async", _invoke)
    answer = asyncio.run(_other_routes()["install"]())
    body = json.loads(answer.body)
    assert answer.status_code == 202 and body["bundle_version"] == "v2" and body["status"] == "complete"
    assert body["tenant_id"] == "acme" and body["acked_workers"] == ["core_worker1"]
