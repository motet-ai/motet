"""
Motet - Deploy CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Unit tests for `motet deploy`: the confirmation prompts of the
    destructive commands (rollback, undeploy), what publish and install
    send, dir-deploy refusing, before any upload, a bundle that is not
    hosted when it names a publisher other than the platform, and
    git-deploy and dir-deploy exiting non-zero (``--json`` too) when the
    publish produced no bundle, was refused or failed.

Dependencies:
    - pytest: Test framework
    - click.testing: CliRunner
    - motet_sdk.cli.deploy: deploy_group

Usage:
    pytest tests/unit/cli/test_deploy_cli.py
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.deploy import deploy_group


class _Resp:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        return self._payload


def _capture_api(monkeypatch: pytest.MonkeyPatch, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def fake_api_request(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append({"method": method, "url": url, **kwargs})
        return _Resp(payload)

    monkeypatch.setattr("motet_sdk.cli.deploy.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.deploy.api_request", fake_api_request)
    return calls


def test_deploy_undeploy_aborts_without_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {})
    runner = CliRunner()

    result = runner.invoke(
        deploy_group,
        ["undeploy", "my-bundle", "--api-url", "http://localhost:8000"],
        input="n\n",
    )

    assert result.exit_code != 0
    assert "Undeploy this bundle?" in result.output
    assert calls == []


def test_deploy_undeploy_with_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"deploy_job_id": "job-1"})
    runner = CliRunner()

    result = runner.invoke(
        deploy_group,
        ["undeploy", "my-bundle", "--yes", "--api-url", "http://localhost:8000"],
    )

    assert result.exit_code == 0, result.output
    assert "Undeploy job accepted" in result.output
    assert calls[0]["method"] == "DELETE"
    assert calls[0]["url"] == "http://localhost:8000/api/v1/deploy/my-bundle"


def test_deploy_rollback_aborts_without_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {})
    runner = CliRunner()

    result = runner.invoke(
        deploy_group,
        [
            "rollback",
            "my-bundle",
            "--version",
            "abc123",
            "--api-url",
            "http://localhost:8000",
        ],
        input="n\n",
    )

    assert result.exit_code != 0
    assert "Rollback this bundle to the specified version?" in result.output
    assert calls == []


def test_deploy_rollback_with_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(
        monkeypatch,
        {
            "bundle_id": "my-bundle",
            "bundle_version": "abc123",
            "deploy_job_id": "job-2",
        },
    )
    runner = CliRunner()

    result = runner.invoke(
        deploy_group,
        [
            "rollback",
            "my-bundle",
            "--version",
            "abc123",
            "--yes",
            "--api-url",
            "http://localhost:8000",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Rollback job accepted" in result.output
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "http://localhost:8000/api/v1/deploy/my-bundle/rollback"
    assert calls[0]["json"] == {"bundle_version": "abc123"}


def test_deploy_undeploy_with_dependents_and_its_refusal_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.cli._output import CliError

    calls = _capture_api(monkeypatch, {"deploy_job_id": "job-1", "status": "undeployed",
                                       "removed_with": [{"bundle_id": "shop", "uninstalled_for": ["acme"]}]})
    result = CliRunner().invoke(deploy_group, ["undeploy", "shop-tools", "--tenant-id", "acme", "--with-dependents",
                                               "--yes", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[0]["params"] == {"tenant_id": "acme", "with_dependents": "true"}
    assert "also uninstalled: shop for acme" in result.output

    def refused(method: str, url: str, **kwargs: Any) -> Any:
        raise CliError("Bundle 'shop-tools' is not uninstalled: other packages depend on it (acme runs shop). ...",
                       kind="api", status=422)

    monkeypatch.setattr("motet_sdk.cli.deploy.api_request", refused)
    result = CliRunner().invoke(deploy_group, ["undeploy", "shop-tools", "--tenant-id", "acme", "--yes",
                                               "--api-url", "http://localhost:8000"])
    assert result.exit_code != 0
    assert "Run it again with --with-dependents to uninstall them too." in result.output


def test_deploy_install_with_deps_and_its_refusal_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.cli._output import CliError

    calls = _capture_api(monkeypatch, {
        "deploy_job_id": "job-3", "bundle_id": "shop", "tenant_id": "acme", "status": "complete",
        "dependencies_installed": [{"bundle_id": "shop-tools", "manifest_version": "0.5.0", "publisher": "platform"}]})
    result = CliRunner().invoke(deploy_group, ["install", "shop", "--tenant-id", "acme", "--with-deps",
                                               "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"bundle_version": "", "publisher": "", "with_dependencies": True}
    assert "also installed: shop-tools 0.5.0 from platform" in result.output

    def refused(method: str, url: str, **kwargs: Any) -> Any:
        raise CliError("Bundle 'shop' is not installed: it depends on shop-tools, which acme does not run. Install it "
                       "with it (with_dependencies), which would install shop-tools 0.5.0 from platform",
                       kind="api", status=422)

    monkeypatch.setattr("motet_sdk.cli.deploy.api_request", refused)
    result = CliRunner().invoke(deploy_group, ["install", "shop", "--tenant-id", "acme",
                                               "--api-url", "http://localhost:8000"])
    assert result.exit_code != 0 and "Run it again with --with-deps to install them too." in result.output


def test_deploy_undeploy_for_one_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"deploy_job_id": "job-1", "status": "undeployed"})
    result = CliRunner().invoke(
        deploy_group, ["undeploy", "my-bundle", "--tenant-id", "acme", "--yes", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[0]["params"] == {"tenant_id": "acme"} and "status: undeployed" in result.output


def test_deploy_install_and_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {
        "deploy_job_id": "job-2", "bundle_id": "sales", "tenant_id": "acme", "bundle_version": "abc123def456",
        "manifest_version": "1.2.0", "status": "complete", "acked_workers": ["core_acme_1"], "failed_workers": [],
        "packages": [
            {"bundle_id": "sales", "publisher": "platform",
             "installed": {"manifest_version": "1.1.0", "bundle_version": "0ld", "follow": "pin", "publisher": "platform",
                           "status": "withdrawn", "missing_dependencies": ["sales-tools"]},
             "versions": [{"manifest_version": "1.2.0", "bundle_version": "abc123def456", "available_to": [], "hosted": True,
                           "runtime": "node26", "sdk_version": "0.1.1", "interface_version": 1},
                          {"manifest_version": "1.1.5", "bundle_version": "fedcba987654", "available_to": [], "hosted": True,
                           "runtime": "python3.14", "sdk_version": None, "interface_version": None}],
             "withdrawn": [{"bundle_version": "0ld000000000", "manifest_version": "1.1.0", "reason": "CVE"}]},
            {"bundle_id": "sales", "publisher": "vendor", "installed": None, "blocked_by": "platform",
             "versions": [{"manifest_version": "2.0.0", "bundle_version": "def456abc123", "available_to": ["acme"]}]},
        ],
    })
    runner = CliRunner()
    result = runner.invoke(deploy_group, ["install", "sales", "--tenant-id", "acme", "--publisher", "vendor",
                                          "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "POST" and calls[0]["url"] == "http://localhost:8000/api/v1/deploy/sales/install"
    assert calls[0]["json"] == {"bundle_version": "", "publisher": "vendor"} and calls[0]["params"] == {"tenant_id": "acme"}
    assert "version: 1.2.0 abc123def456" in result.output and "acked_workers: ['core_acme_1']" in result.output

    result = runner.invoke(deploy_group, ["packages", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[1]["url"] == "http://localhost:8000/api/v1/deploy/packages" and calls[1]["params"] == {}
    assert "sales  publisher platform  running 1.1.0 (pin, withdrawn)  needs sales-tools (not installed)" in result.output
    assert "1.2.0      abc123def456  for every tenant  hosted  node26  sdk 0.1.1  interface 1" in result.output
    # Nothing recorded shows "-", never a guess; a version without a runtime shows none of the three.
    assert "1.1.5      fedcba987654  for every tenant  hosted  python3.14  sdk -  interface -" in result.output
    assert "def456abc123  for acme\n" in result.output
    assert "1.1.0      0ld000000000  withdrawn: CVE" in result.output
    assert "sales  publisher vendor  not installed: runs sales from platform" in result.output
    assert "2.0.0      def456abc123  for acme" in result.output

    result = runner.invoke(deploy_group, ["packages", "--json", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    listed = json.loads(result.output)["packages"][0]["versions"]
    assert [(v["runtime"], v["sdk_version"], v["interface_version"]) for v in listed] == [
        ("node26", "0.1.1", 1), ("python3.14", None, None)]


def test_deploy_publish_names_the_publisher_and_who_may_install(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {"deploy_job_id": "job-3", "bundle_id": "sales"})
    result = CliRunner().invoke(deploy_group, [
        "git-deploy", "--repo-url", "https://example.com/r.git", "--branch", "main", "--path", "bundles/sales",
        "--publisher", "vendor", "--available-to", "acme", "--available-to", "globex", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"repo_url": "https://example.com/r.git", "branch": "main", "path": "bundles/sales",
                                "interactive": False, "available_to": ["acme", "globex"], "publisher": "vendor"}
    # Without them the body names no publisher: the API takes the caller's own registry.
    CliRunner().invoke(deploy_group, ["git-deploy", "--repo-url", "u", "--branch", "b", "--path", "p",
                                      "--api-url", "http://localhost:8000"])
    assert "publisher" not in calls[1]["json"] and calls[1]["json"]["available_to"] == []


def test_deploy_withdraw_confirms_and_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_api(monkeypatch, {
        "bundle_id": "sales", "publisher": "vendor", "bundle_version": "abc123def456", "manifest_version": "1.2.0",
        "running": ["acme", "globex"], "copies_removed": ["initech"],
        "copies_kept": ["umbrella"]})
    runner = CliRunner()
    result = runner.invoke(deploy_group, ["withdraw", "sales", "--version", "abc123def456", "--api-url", "http://localhost:8000"],
                           input="n\n")
    assert result.exit_code != 0 and calls == [] and "Withdraw this package version?" in result.output
    result = runner.invoke(deploy_group, ["withdraw", "sales", "--version", "abc123def456", "--publisher", "vendor",
                                          "--reason", "CVE", "--yes", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "POST" and calls[0]["url"] == "http://localhost:8000/api/v1/deploy/sales/withdraw"
    assert calls[0]["json"] == {"bundle_version": "abc123def456", "publisher": "vendor", "reason": "CVE"}
    assert "still running it: acme, globex" in result.output and "copies removed from: initech" in result.output
    assert "unused copies kept" in result.output and "umbrella" in result.output


def test_deploy_history_prints_what_happened(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture_api(monkeypatch, {"history": [
        {"event": "install", "at": 1790000000.0, "by": "ann", "bundle_version": "abc123def456xyz", "manifest_version": "1.0.0", "owner": "acme"},
        {"event": "uninstall", "at": 1790000600.0, "by": "bob", "bundle_version": "abc123def456xyz", "owner": "acme"},
    ]})
    result = CliRunner().invoke(deploy_group, ["history", "sales", "--tenant-id", "acme", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert "install    1.0.0 abc123def456  tenant=acme  by=ann" in result.output
    assert "uninstall" in result.output and "by=bob" in result.output


def _bundle_dir(root: Any, *, hosted: bool, code: bool = False) -> Any:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.yaml").write_text("format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '0.1.0'\n")
    if hosted:
        (root / "config").mkdir()
        (root / "config" / "exec.yaml").write_text("worker_requirements_path: worker/requirements.txt\n")
    if code:
        (root / "commands").mkdir()
        (root / "commands" / "lookup.py").write_text("# a command\n")
    return root


def test_dir_deploy_names_the_dependencies_an_organization_does_not_run(monkeypatch, tmp_path) -> None:
    (tmp_path / "manifest.yaml").write_text("name: shop\ntype: app\nversion: '1.0.0'\ndepends_on: [shop-tools]\n")
    _capture_api(monkeypatch, {"deploy_job_id": "job-9", "bundle_id": "shop", "bundle_version": "v1",
                               "status": "complete", "missing_dependencies": {"acme": ["shop-tools"]}})
    result = CliRunner().invoke(deploy_group, ["dir-deploy", str(tmp_path), "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert ("acme does not run shop-tools, which shop depends on: install it there (deploy install --with-deps)"
            in result.output)


def test_dir_deploy_sends_every_bundle_type_for_any_publisher(monkeypatch, tmp_path) -> None:
    """Every publisher publishes every type: the CLI leaves what the stack refuses to the platform."""
    calls = _capture_api(monkeypatch, {"deploy_job_id": "job-4", "bundle_id": "sales", "status": "complete"})
    plain = str(_bundle_dir(tmp_path / "plain", hosted=False))
    hosted = str(_bundle_dir(tmp_path / "hosted", hosted=True))
    coded = str(_bundle_dir(tmp_path / "coded", hosted=False, code=True))
    for args in (["dir-deploy", plain, "--publisher", "acme"], ["dir-deploy", hosted, "--publisher", "acme"],
                 ["dir-deploy", coded, "--publisher", "acme"], ["dir-deploy", plain, "--publisher", "platform"],
                 ["dir-deploy", plain]):
        result = CliRunner().invoke(deploy_group, [*args, "--api-url", "http://localhost:8000"])
        assert result.exit_code == 0, result.output
    assert len(calls) == 5


def test_deploy_namespaces_lists_each_namespace_and_its_bundles(monkeypatch) -> None:
    calls = _capture_api(monkeypatch, {"tenant_id": "acme", "total": 1, "namespaces": [
        {"namespace": "sales", "publishers": ["acme"], "bundles": [
            {"bundle_id": "sales", "type": "app", "publisher": "acme", "bundle_version": "abc123def456789"},
            {"bundle_id": "sales-tools", "type": "tools", "publisher": "acme", "bundle_version": "def456"}]}]})
    result = CliRunner().invoke(deploy_group, ["namespaces", "--tenant-id", "acme", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == "http://localhost:8000/api/v1/deploy/namespaces"
    assert calls[0]["params"] == {"tenant_id": "acme"}
    assert "sales  publisher acme" in result.output and "sales-tools" in result.output and "tools" in result.output


@pytest.mark.parametrize("answer", [
    # dev-ovh 2026-10-12 (job ceaf34d6): the platform refused the hosted bundle and the API said 202 publishing.
    {"deploy_job_id": "ceaf34d6", "bundle_id": "", "bundle_version": "", "status": "publishing"},
    {"deploy_job_id": "job-5", "status": "error"},
])
def test_dir_deploy_fails_when_the_publish_produced_no_bundle(monkeypatch, tmp_path, answer) -> None:
    import json

    from motet_sdk.cli import main_group

    _capture_api(monkeypatch, answer)
    hosted = str(_bundle_dir(tmp_path / "hosted", hosted=True))
    result = CliRunner().invoke(deploy_group, ["dir-deploy", hosted, "--api-url", "http://localhost:8000"])
    assert result.exit_code != 0 and "produced no bundle" in result.output
    # With --json too: the failure document, not a result a pipeline would read a version from.
    result = CliRunner().invoke(main_group, ["deploy", "dir-deploy", hosted, "--json", "--api-url", "http://localhost:8000"])
    assert result.exit_code != 0
    doc = json.loads(result.output)
    assert doc["ok"] is False and "produced no bundle" in doc["error"]["message"]


def test_dir_deploy_json_fails_on_a_failed_publish_and_keeps_its_version(monkeypatch, tmp_path) -> None:
    import json

    _capture_api(monkeypatch, {"deploy_job_id": "job-6", "bundle_id": "sales", "bundle_version": "v1", "status": "failed"})
    hosted = str(_bundle_dir(tmp_path / "hosted", hosted=True))
    result = CliRunner().invoke(deploy_group, ["dir-deploy", hosted, "--json", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 1
    assert json.loads(result.output)["bundle_version"] == "v1"


def test_dir_deploy_fails_on_a_refusal_the_api_answers_4xx(monkeypatch, tmp_path) -> None:
    from motet_sdk.cli._output import CliError

    def refused(method: str, url: str, **kwargs: Any) -> Any:
        raise CliError("API error 422: Bundle 'sales' is refused: this stack does not host bundles", kind="api", status=422)

    monkeypatch.setattr("motet_sdk.cli.deploy.get_api_headers", lambda: {})
    monkeypatch.setattr("motet_sdk.cli.deploy.api_request", refused)
    hosted = str(_bundle_dir(tmp_path / "hosted", hosted=True))
    result = CliRunner().invoke(deploy_group, ["dir-deploy", hosted, "--api-url", "http://localhost:8000"])
    assert result.exit_code == 1 and "does not host bundles" in result.output


def test_git_deploy_fails_when_the_deploy_produced_no_bundle_or_failed(monkeypatch) -> None:
    args = ["git-deploy", "--repo-url", "u", "--branch", "b", "--path", "p", "--api-url", "http://localhost:8000"]
    _capture_api(monkeypatch, {"deploy_job_id": "job-7", "bundle_id": "", "status": "publishing"})
    assert CliRunner().invoke(deploy_group, args).exit_code != 0
    _capture_api(monkeypatch, {"deploy_job_id": "job-8", "bundle_id": "sales", "status": "failed"})
    result = CliRunner().invoke(deploy_group, args)
    assert result.exit_code == 1 and "Deploy failed" in result.output


def test_deploy_list_shows_each_hosted_installs_runtime_sdk_and_interface(monkeypatch: pytest.MonkeyPatch) -> None:
    _capture_api(monkeypatch, {"bundles": [
        {"bundle_id": "sales", "bundle_version": "abc123def456", "status": "complete",
         "catalog": {"commands": ["sales.lookup"], "runtime": "python3.14", "sdk_version": "0.9.0", "interface_version": 1}},
        {"bundle_id": "notes", "bundle_version": "def456abc123", "status": "complete",
         "catalog": {"skills": ["hello"], "runtime": None, "sdk_version": None, "interface_version": None}},
    ]})
    result = CliRunner().invoke(deploy_group, ["list", "--api-url", "http://localhost:8000"])
    assert result.exit_code == 0, result.output
    assert "runtime: python3.14  sdk 0.9.0  interface 1" in result.output
    assert result.output.count("runtime:") == 1


def test_a_publish_names_the_organizations_it_is_for_and_says_them_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    calls = _capture_api(monkeypatch, {"bundle_id": "sales", "status": "complete", "installed_for": ["acme"]})
    (tmp_path / "manifest.yaml").write_text("name: sales\n", encoding="utf-8")
    published = CliRunner().invoke(deploy_group, ["dir-deploy", str(tmp_path), "--tenant-id", "acme"])
    assert published.exit_code == 0 and "installed for: acme" in published.output, published.output
    assert json.loads(calls[0]["data"]["targeting"]) == {"tenant_ids": ["acme"]}
    CliRunner().invoke(deploy_group, ["git-deploy", "--repo-url", "u", "--branch", "main", "--path", ".", "--tenant-id", "*"])
    assert calls[1]["json"]["targeting"] == {"tenant_ids": ["*"]}
    # Without one the platform decides: an organization's own admin publishes for their own.
    CliRunner().invoke(deploy_group, ["dir-deploy", str(tmp_path)])
    assert not calls[2]["data"]


def test_every_organization_is_said_in_words(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _capture_api(monkeypatch, {"bundle_id": "sales", "status": "complete", "installed_for": ["*"]})
    (tmp_path / "manifest.yaml").write_text("name: sales\n", encoding="utf-8")
    published = CliRunner().invoke(deploy_group, ["dir-deploy", str(tmp_path), "--tenant-id", "*"])
    assert "installed for: every organization" in published.output
