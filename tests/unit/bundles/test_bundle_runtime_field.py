"""
Motet - A hosted bundle's runtime field: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A ``tools`` bundle names the runtime its bundle process runs on in
    ``config/exec.yaml`` ``runtime:``. The reader takes only a runtime
    this release runs (``python3.14``); lint refuses anything else and a
    ``runtime`` in a bundle of another type. Every ``tools`` version's
    catalog records ``exec.runtime``, the default when it names none, and
    ``version_runtime`` reads it back (the default for a catalog that
    records none, None for a bundle without code). ``version_process``
    reads the SDK and interface version describe recorded in
    ``bundle_process`` for a Python and a Node runtime alike, None for
    each value not recorded. A hot deploy that
    changes the runtime is refused: only publish builds an image.

Dependencies:
    - motet_sdk.bundle_runtimes: declared_runtime, DEFAULT_RUNTIME
    - motet.core.bundles.bundle_lint: the exec config lint
    - motet.core.bundles.bundle_catalog: _extract_bundle_catalog
    - motet.core.bundles.hosting: version_runtime, version_process
    - motet.core.bundles.deploy: _hot_deploy_pinned_exec

Usage:
    pytest tests/unit/bundles/test_bundle_runtime_field.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.bundles import bundle_lint
from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
from motet.core.bundles.deploy import _hot_deploy_pinned_exec
from motet.core.bundles.deploy_models import BundleDeployError
from motet.core.bundles.hosting import version_process, version_runtime
from motet_sdk.bundle_runtimes import BUNDLE_RUNTIMES, DEFAULT_RUNTIME, declared_runtime
from motet_sdk.bundle_types import bundle_parts

pytestmark = pytest.mark.unit

MANIFEST = b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '0.1.0'\n"
SKILLS_MANIFEST = b"format_version: '1'\ntype: skills\nnamespace: sales\nname: sales\nversion: '0.1.0'\n"
COMMAND = b"from motet_sdk import motet\n\n@motet.command()\ndef lookup(data, motet):\n    return {}\n"
SKILL = b"---\nname: hello\ndescription: Says hello.\n---\nSay hello.\n"
PINNED = "registry.example/bundle@sha256:" + "a" * 64


def test_the_reader_takes_a_runtime_this_release_runs_and_nothing_else() -> None:
    assert DEFAULT_RUNTIME == "python3.14" and BUNDLE_RUNTIMES == ("python3.14", "node26")
    assert declared_runtime({"runtime": "python3.14"}) == "python3.14"
    assert declared_runtime({"runtime": " python3.14 "}) == "python3.14"
    assert declared_runtime({"runtime": "node26"}) == "node26"
    assert declared_runtime({}) is None
    for gone in ("node22", "python3.11"):
        with pytest.raises(ValueError, match=f"'{gone}' is not a runtime this release runs"):
            declared_runtime({"runtime": gone})
    for bad in ("", 3.14, ["python3.14"]):
        with pytest.raises(ValueError, match="must be a runtime name"):
            declared_runtime({"runtime": bad})


def test_lint_takes_a_known_runtime_and_refuses_another() -> None:
    assert bundle_lint._lint_exec_config_file("config/exec.yaml", "runtime: python3.14\n") == []
    errors = bundle_lint._lint_exec_config_file("config/exec.yaml", "runtime: python3.13\n")
    assert [e.severity for e in errors] == ["error"]
    assert "config/exec runtime 'python3.13' is not a runtime this release runs" in errors[0].message


def test_only_a_tools_bundle_names_a_runtime() -> None:
    files = {"manifest.yaml": SKILLS_MANIFEST, "skills/hello/SKILL.md": SKILL,
             "config/exec.yaml": b"runtime: python3.14\n"}
    parts = bundle_parts(files)
    assert "tools" in parts and "skills" in parts


def test_every_tools_version_records_its_runtime() -> None:
    bare = _extract_bundle_catalog("sales", {"manifest.yaml": MANIFEST, "commands/lookup.py": COMMAND})
    assert bare["exec"]["runtime"] == DEFAULT_RUNTIME
    declared = _extract_bundle_catalog("sales", {
        "manifest.yaml": MANIFEST, "commands/lookup.py": COMMAND,
        "config/exec.yaml": b"runtime: python3.14\nworker_requirements_path: worker/requirements.txt\n",
        "worker/requirements.txt": b"tabulate==0.9.0\n"})
    assert declared["exec"]["runtime"] == "python3.14"
    assert declared["exec"]["worker_requirements_path"] == "worker/requirements.txt"
    skills = _extract_bundle_catalog("sales", {"manifest.yaml": SKILLS_MANIFEST, "skills/hello/SKILL.md": SKILL})
    assert "runtime" not in (skills.get("exec") or {})


def test_version_runtime_reads_the_catalog_with_the_default_for_one_that_records_none() -> None:
    assert version_runtime({"type": "tools", "exec": {"runtime": "python3.14"}}) == "python3.14"
    assert version_runtime({"type": "tools", "exec": {"worker_image_ref": PINNED}}) == DEFAULT_RUNTIME
    assert version_runtime({"type": "tools"}) == DEFAULT_RUNTIME
    assert version_runtime({"type": "skills", "exec": {"runtime": "python3.14"}}) is None
    assert version_runtime({"type": "app"}) is None and version_runtime(None) is None


def _described(sdk: Dict[str, Any], protocol: Dict[str, Any]) -> Dict[str, Any]:
    """The ``bundle_process`` publish stores from a describe answer."""
    return {"sdk": sdk, "protocol": protocol}


def test_version_process_reads_what_a_python_runtimes_describe_recorded() -> None:
    catalog = {"type": "tools", "exec": {"runtime": "python3.14"},
               "bundle_process": _described({"name": "motet-sdk", "version": "0.9.0"},
                                            {"name": "motet.bundle", "version": 1, "interface": 1})}
    assert version_process(catalog) == {"sdk_version": "0.9.0", "interface_version": 1}


def test_version_process_reads_what_a_node_runtimes_describe_recorded() -> None:
    catalog = {"type": "tools", "exec": {"runtime": "node26"},
               "worker_build": {"registry": "npm", "sdk": {"version": "0.1.1"}, "node": "24.11.0"},
               "bundle_process": _described({"name": "@motet/sdk", "version": "0.1.1"},
                                            {"name": "motet.bundle", "version": 1, "interface": 1})}
    assert version_runtime(catalog) == "node26"
    assert version_process(catalog) == {"sdk_version": "0.1.1", "interface_version": 1}


def test_version_process_is_none_for_what_the_catalog_does_not_record() -> None:
    nothing = {"sdk_version": None, "interface_version": None}
    # A hosted version published without a describe record: the runtime has its default, the rest is not guessed.
    assert version_process({"type": "tools", "exec": {"runtime": "python3.14"}}) == nothing
    # An SDK that answered no interface, or malformed values, read as not recorded.
    assert version_process({"type": "tools", "bundle_process": _described(
        {"version": "0.8.0"}, {"name": "motet.bundle", "version": 1})}) == {"sdk_version": "0.8.0",
                                                                             "interface_version": None}
    assert version_process({"type": "tools", "bundle_process": {"sdk": "0.9.0", "protocol": None}}) == nothing
    assert version_process({"type": "tools", "bundle_process": _described(
        {"version": ""}, {"interface": True})}) == nothing
    # A bundle without code has no process at all.
    skills = {"type": "skills", "bundle_process": _described({"version": "0.9.0"}, {"interface": 1})}
    assert version_process(skills) == nothing
    assert version_process(None) == nothing and version_process({"type": "app"}) == nothing


def _published(monkeypatch: pytest.MonkeyPatch, exec_block: Dict[str, Any]) -> None:
    from motet.core.bundles import registry_views

    monkeypatch.setattr(registry_views, "fleet_catalog", lambda *_a, **_k: {"type": "tools", "exec": exec_block})


def test_a_hot_deploy_keeps_the_pin_while_the_runtime_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _published(monkeypatch, {"worker_image_ref": PINNED, "worker_requirements_sha256": "abc"})
    kept = _hot_deploy_pinned_exec(object(), "sales", {"worker_requirements_sha256": "abc", "runtime": DEFAULT_RUNTIME})
    assert kept["worker_image_ref"] == PINNED and kept["runtime"] == DEFAULT_RUNTIME


def test_a_hot_deploy_that_changes_the_runtime_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _published(monkeypatch, {"worker_image_ref": PINNED, "worker_requirements_sha256": "abc", "runtime": "python3.13"})
    with pytest.raises(BundleDeployError, match="changed its runtime to python3.14; publish it") as raised:
        _hot_deploy_pinned_exec(object(), "sales", {"worker_requirements_sha256": "abc", "runtime": DEFAULT_RUNTIME})
    assert raised.value.details["published"] == "python3.13"
