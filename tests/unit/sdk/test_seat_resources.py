"""
Motet - Bundle resources (min_size, max_seats) tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A manifest's ``resources`` states what a bundle needs to run: lint
    holds ``min_size`` to the classes its type runs in (never the
    platform's ``xsmall``) and ``max_seats`` to tools bundles; an
    ``x-seat.size_class`` is read as the minimum when the manifest names
    none; the catalog carries the pair; publish caps a publisher other than
    the platform at ``large`` and four seats; the runtime's seat roles use
    the SDK's class memory, and ``motet bundle run`` picks the class the
    platform picks.

Dependencies:
    - motet_sdk.seat_resources: the rules
    - motet.core.bundles.bundle_catalog, deploy: the catalog and the publish refusal

Usage:
    pytest tests/unit/sdk/test_seat_resources.py -q

Notes:
    - ``manifest_problems`` runs these checks wherever lint runs (CLI, upload, publish).
"""

from __future__ import annotations

import pytest

from motet_sdk import seat_resources as res
from motet_sdk.bundle_types import manifest_problems

pytestmark = pytest.mark.unit

SERVER_LARGE = {"server.yaml": b"transport: stdio\nexec_image: x\ncommand: run\nx-seat:\n  size_class: large\n"}


def test_a_tools_bundle_declares_its_minimum_and_seats() -> None:
    manifest = {"type": "tools", "resources": {"min_size": "large", "max_seats": 2}}
    assert res.resources_problems(manifest, {}) == []
    assert res.declared_resources(manifest, {}) == {"min_size": "large", "max_seats": 2}
    assert res.declared_resources({"type": "tools"}, {}) == {"min_size": "", "max_seats": 1}


@pytest.mark.parametrize(("manifest", "found"), [
    ({"type": "mcp", "resources": {"min_size": "xsmall"}}, "the platform's own class"),
    ({"type": "skills", "resources": {"min_size": "xlarge"}}, "must be one of small, medium, large for a skills bundle"),
    ({"type": "tools", "resources": {"min_size": "small"}}, "must be one of medium, large, xlarge for a tools bundle"),
    ({"type": "skills", "resources": {"max_seats": 2}}, "max_seats is for a tools bundle"),
    ({"type": "tools", "resources": {"max_seats": 0}}, "a whole number of seats, 1 or more"),
    ({"type": "app", "resources": {"min_size": "medium"}}, "an app bundle has no runtime"),
    ({"type": "tools", "resources": "big"}, "resources must be a mapping"),
    ({"type": "tools", "resources": {"gpu": 1}}, "takes min_size and max_seats, not gpu"),
])
def test_lint_names_what_is_wrong(manifest: dict, found: str) -> None:
    assert any(found in problem for problem in res.resources_problems(manifest, {}))


def test_an_x_seat_size_class_is_the_minimum_unless_the_manifest_names_another() -> None:
    assert res.declared_resources({"type": "mcp"}, SERVER_LARGE) == {"min_size": "large"}
    assert res.resources_problems({"type": "mcp"}, SERVER_LARGE) == []
    clash = res.resources_problems({"type": "mcp", "resources": {"min_size": "small"}}, SERVER_LARGE)
    assert clash and "name the minimum once" in clash[0]
    exec_medium = {"config/exec.yaml": b"x-seat:\n  size_class: medium\n"}
    assert res.declared_resources({"type": "skills"}, exec_medium) == {"min_size": "medium"}


def test_manifest_problems_runs_the_resources_rules() -> None:
    manifest = {"format_version": "1", "type": "tools", "namespace": "sales", "name": "sales", "version": "0.1.0",
                "resources": {"min_size": "xsmall"}}
    files = {"commands/lookup.py": b"from motet_sdk import motet\n"}
    assert any("platform's own class" in p for p in manifest_problems(manifest, files))


def test_publish_caps_a_publisher_below_the_platform() -> None:
    assert "above 'large'" in res.publisher_cap_problem({"min_size": "xlarge"}, platform=False)
    assert res.publisher_cap_problem({"min_size": "xlarge"}, platform=True) == ""
    assert "above 4" in res.publisher_cap_problem({"max_seats": 5}, platform=True)
    assert res.publisher_cap_problem({"min_size": "large", "max_seats": 4}, platform=False) == ""


def test_the_default_size_is_the_larger_of_the_types_and_the_minimum() -> None:
    assert res.default_size("tools") == "medium" and res.default_size("tools", "large") == "large"
    assert res.default_size("mcp") == "small" and res.default_size("skills", "medium") == "medium"


def test_the_catalog_carries_resources_and_publish_refuses_above_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import bundle_image_build as build
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
    from motet.core.bundles.deploy import _require_publishable
    from motet.core.bundles.deploy_models import BundleDeployError

    manifest = (b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '0.1.0'\n"
                b"resources:\n  min_size: xlarge\n  max_seats: 2\n")
    files = {"manifest.yaml": manifest,
             "commands/lookup.py": b"from motet_sdk import motet\n\n@motet.command()\ndef lookup(data, motet):\n    return {}\n"}
    catalog = _extract_bundle_catalog("sales", files)
    assert catalog["resources"] == {"min_size": "xlarge", "max_seats": 2}
    monkeypatch.setenv(build.ENV_HOSTING_ENABLED, "true")
    _require_publishable("sales", catalog, "platform")
    with pytest.raises(BundleDeployError, match="above 'large'"):
        _require_publishable("sales", catalog, "acme")


def test_the_sdks_class_memory_is_the_runtimes() -> None:
    from motet.core.distributed.seats import roles
    from motet_sdk import seat_resources as res

    assert res.CLASS_MEMORY_MIB == {name: size.mem_mib for name, size in roles.SIZE_CLASSES.items()}
    assert res.BUNDLE_RUNTIME_RESERVE_MIB == roles.BUNDLE_RUNTIME_RESERVE_MIB
    for name in ("", "medium", "large", "xlarge", "small"):
        assert res.bundle_process_memory_mib(name) == roles.bundle_process_memory_mib(name)


def test_a_local_run_picks_the_class_the_platform_picks() -> None:
    from motet.core.bundles.seat_settings import effective_seat_size
    from motet_sdk.bundle_build import run
    from motet_sdk.seat_resources import declared_resources

    for manifest, files in (({"type": "tools"}, {}),
                            ({"type": "tools", "resources": {"min_size": "large"}}, {}),
                            ({"type": "tools"}, {"config/exec.yaml": b"x-seat: {size_class: large}\n"})):
        catalog = {"type": manifest["type"], "resources": declared_resources(manifest, files)}
        assert run._run_class(manifest, files) == effective_seat_size(catalog)


def test_a_local_run_gives_the_process_its_minimums_memory_and_says_when_it_ran_short(monkeypatch) -> None:
    from types import SimpleNamespace

    from motet_sdk.bundle_build import run

    tools = {"type": "tools"}
    assert run._run_class({**tools, "resources": {"min_size": "large"}}, {}) == "large"
    assert run._run_class(tools, {}) == run._run_class({**tools, "resources": {"min_size": "huge"}}, {}) == "medium"
    assert run._run_class({}, {}) == "medium"
    assert run._run_class(tools, {"config/exec.yaml": b"x-seat: {size_class: xlarge}\n"}) == "xlarge"
    answers = {"memory.peak": "503316480\n", "memory.events": "low 0\nhigh 0\nmax 4\noom 1\noom_kill 1\n"}
    monkeypatch.setattr(run.sdk_build, "_docker", lambda argv, timeout=0: SimpleNamespace(
        returncode=0, stdout=answers[argv[-1].rsplit("/", 1)[-1]], stderr=""))
    memory = run._process_memory("motet-run-x-bundle", "medium", 512)
    assert memory == {"size_class": "medium", "limit_mib": 512, "peak_mib": 480, "oom_kills": 1}
    assert run.memory_warnings(memory) == [
        "the bundle process ran out of its 512 MiB (class medium): declare a larger resources.min_size"]
    assert run.memory_warnings({**memory, "oom_kills": 0}) == [
        "the bundle process used 480 of its 512 MiB at peak (class medium): consider a larger resources.min_size"]
    assert run.memory_warnings({**memory, "oom_kills": 0, "peak_mib": 200}) == []
