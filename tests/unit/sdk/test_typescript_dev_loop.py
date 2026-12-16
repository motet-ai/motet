"""
Motet - The TypeScript developer loop: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    What a TypeScript bundle's author runs before publish, held to what
    publish and a seat do:

    - ``bundle check``'s warning about a ``catch`` in a resumable command
      that does not rethrow (``node_rules.control_error_warnings``), and
      its warning about a camelCase input field in a described schema
      (``node_rules.schema_name_warnings``), printed under the describe step;
    - ``bundle test``'s summary of Node's JUnit output;
    - ``bundle run``'s bundle process by runtime (the container's serve
      command and environment), the ``plain`` launcher starting a Node
      bundle's own ``@motet/sdk`` host, and the refusal of ``in-process``;
    - ``create-motet-bundle``'s own tests, and a scaffolded bundle's tests
      and type check passing as written.

    ``test_run_test_and_typecheck_in_docker`` runs ``bundle run``, ``bundle
    test`` and the ``typecheck`` step against a local bundle-base-node
    (``MOTET_TEST_BUNDLE_BASE_NODE_IMAGE``); it skips without one. The Node
    tests skip without Node 22.18 and the SDK's dev dependencies.

Dependencies:
    - motet_sdk.bundle_build: node_rules, run, testrun, check
    - motet_sdk.local_runtime: the plain launcher
    - tests.fixtures.typescript_sdk: Node, the SDK's dev dependencies, the linked package

Usage:
    pytest tests/unit/sdk/test_typescript_dev_loop.py -q
    MOTET_TEST_BUNDLE_BASE_NODE_IMAGE=local/bundle-base-node:dev pytest tests/unit/sdk/test_typescript_dev_loop.py -q
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from motet_sdk.bundle_build import node_rules
from motet_sdk.bundle_build.run import bundle_container_args, bundle_host_argv
from motet_sdk.bundle_build.testrun import summarize_junit
from motet_sdk.bundle_runtimes import node_flags
from tests.fixtures.typescript_sdk import PACKAGE, REPO, link_sdk, require_node, require_packages

pytestmark = pytest.mark.unit

HOSTED_DEMO_TS = REPO / "tests" / "bundles" / "hosted-demo-ts"
NPM = REPO / "motet-sdk" / "npm"
NODE_EXEC = b"runtime: node26\nworker_lockfile_path: package-lock.json\n"


def test_a_catch_in_a_resumable_module_must_rethrow_or_check_control_errors() -> None:
    files = {
        "config/exec.yaml": NODE_EXEC,
        "commands/a.ts": b"""import { command, isControlError } from "@motet/sdk";
export const a = command({ name: "a", description: "A.", resumable: true }, async (_d, motet) => {
  try { await motet.do("x", {}, { suspend: true }); } catch (e) { return { failed: true }; }
  try { await motet.do("y", {}, { suspend: true }); } catch (e) { if (isControlError(e)) throw e; }
  try { await motet.do("z", {}, { suspend: true }); } catch { throw new Error("z failed"); }
});
""",
        "commands/b.ts": b"""import { command } from "@motet/sdk";
export const b = command({ name: "b", description: "B." }, async () => { try { JSON.parse("x"); } catch { return 1; } });
""",
    }
    warnings = node_rules.control_error_warnings(files)
    assert [(w["file"], w["line"], w["severity"]) for w in warnings] == [("commands/a.ts", 3, "warning")]
    assert "isControlError" in warnings[0]["message"]
    found = node_rules.runtime_errors(files)
    assert any(w["severity"] == "warning" for w in found)


def test_a_camelcase_input_field_is_a_warning_wherever_it_is_in_the_schema(capsys: pytest.CaptureFixture[str]) -> None:
    rows = [
        {"kind": "command", "name": "shop.order", "schema": {"type": "object", "properties": {
            "order_id": {"type": "string"},
            "maxItems": {"type": "number"},
            "lines": {"type": "array", "items": {"type": "object", "properties": {"unitPrice": {"type": "number"}}}},
            "notes": {"type": "object", "properties": {"text": {"type": "string"}}},
        }}},
        {"kind": "tool", "name": "shop.shout", "schema": {"type": "object", "properties": {"text": {"type": "string"}}}},
    ]
    warnings = node_rules.schema_name_warnings(rows)
    assert [(w["name"], w["field"], w["severity"]) for w in warnings] == [
        ("shop.order", "maxItems", "warning"), ("shop.order", "lines.unitPrice", "warning")]
    assert "snake_case" in warnings[0]["message"]

    from motet_sdk.cli.bundle import _echo_check

    _echo_check({"bundle": {"id": "shop", "version": "1"}, "sdk": "v0", "ok": True, "steps": [
        {"name": "describe", "ok": True, "commands": rows[:1], "tools": rows[1:], "protocol": {}, "warnings": warnings}]})
    out = capsys.readouterr().out
    assert "input field 'maxItems' is camelCase" in out and "check passed" in out


def test_node_junit_output_gives_the_same_summary() -> None:
    xml = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testcase name="adds" time="0.002" classname="test"/>
  <testsuite name="tables">
    <testcase name="lines up" time="0.001" classname="test"><failure message="expected 1 to equal 2"/></testcase>
    <testcase name="later" time="0" classname="test"><skipped/></testcase>
  </testsuite>
</testsuites>"""
    summary = summarize_junit(xml)
    assert {k: summary[k] for k in ("tests", "failures", "errors", "skipped")} == {
        "tests": 3, "failures": 1, "errors": 0, "skipped": 1}
    assert summary["failed"] == [{"test": "test::lines up", "message": "expected 1 to equal 2"}]
    pytest_xml = '<testsuites><testsuite tests="2" failures="0" errors="0" skipped="0" time="0.1"></testsuite></testsuites>'
    assert summarize_junit(pytest_xml)["tests"] == 2


def test_the_bundle_container_runs_the_runtimes_host() -> None:
    python = bundle_host_argv("python3.14", bundle_id="b")
    assert python[:4] == ["/opt/python/3.14/bin/python3", "-I", "-S", "-c"]
    assert python[5:8] == ["/opt/bundle", "motet_sdk.process.host", "serve"]
    node = bundle_host_argv("node26", bundle_id="b", memory_mib=512)
    assert node[0] == "/opt/node/26/bin/node" and "--max-old-space-size=384" in node
    assert "/opt/bundle/node_modules/@motet/sdk/dist/host.js" in node and node[-2:] == ["--packages", "/opt/bundle"]
    args = bundle_container_args("c", volume="v", files_dir="/f", bundle_id="b", image="i", run_label="r", runtime="node26")
    assert "NODE_USE_ENV_PROXY=1" in args and "--network" in args
    assert args[args.index("i") + 1:args.index("i") + 5] == ["/opt/python/3.14/bin/python3", "-I", "-S",
                                                         "/opt/motet/sdk-python/motet_sdk/process/init.py"]
    assert "NODE_USE_ENV_PROXY=1" not in bundle_container_args("c", volume="v", files_dir="/f", bundle_id="b", image="i",
                                                               run_label="r")
    assert node_flags() == ["--disable-warning=ExperimentalWarning", "--disable-proto=throw", "--expose-gc"]


def _demo_copy(tmp_path: Path) -> Path:
    bundle = tmp_path / "hosted-demo-ts"
    shutil.copytree(HOSTED_DEMO_TS, bundle, ignore=shutil.ignore_patterns("node_modules"))
    return bundle


def test_the_plain_launcher_needs_the_bundles_own_sdk_and_in_process_is_python_only(tmp_path: Path) -> None:
    from motet_sdk.local_runtime import LocalRuntime, LocalRuntimeError, local_node_host

    bundle = _demo_copy(tmp_path)
    with pytest.raises(LocalRuntimeError, match="npm install"):
        local_node_host(bundle)
    with pytest.raises(LocalRuntimeError, match="runs in a Node process"):
        LocalRuntime(bundle, launcher="in-process")
    link_sdk(bundle)
    assert local_node_host(bundle) == str((PACKAGE / "src" / "host.ts").resolve())


def test_the_plain_launcher_runs_a_node_bundle_on_its_own_sdk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    require_packages()
    from motet_sdk.local_runtime import ENV_LOCAL_BUNDLE_HOST, LocalRuntime

    monkeypatch.delenv(ENV_LOCAL_BUNDLE_HOST, raising=False)
    bundle = link_sdk(_demo_copy(tmp_path))
    with LocalRuntime(bundle, launcher="plain", fresh=True) as rt:
        run = rt.call("format_table", {"rows": [["a", 1]], "headers": ["x", "n"]})
        assert run.ok and run.data["table"] == "x  n\n-  -\na  1", run.error
        assert rt.report()["violations"] == []


def test_the_scaffolds_own_tests_pass() -> None:
    node = require_node()
    package = NPM / "create-motet-bundle"
    tests = sorted(str(p) for p in (package / "test").glob("*.test.mjs"))
    assert tests
    ran = subprocess.run([node, "--test", *tests], cwd=package, capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-2000:]
    assert re.search(r"^ℹ fail 0$", ran.stdout, re.MULTILINE), ran.stdout[-2000:]


def test_a_scaffolded_bundle_passes_its_tests_and_type_check(tmp_path: Path) -> None:
    node = require_packages()
    made = subprocess.run([node, str(NPM / "create-motet-bundle" / "index.mjs"), "shop", "--no-install",
                           "--description", "Shop tools"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert made.returncode == 0, made.stderr
    bundle = link_sdk(tmp_path / "shop")
    (bundle / "node_modules" / "@types").symlink_to(PACKAGE / "node_modules" / "@types", target_is_directory=True)
    files = {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob("*") if p.is_file()
             and "node_modules" not in p.parts}
    assert node_rules.control_error_warnings(files) == []
    tested = subprocess.run([node, "--test", "--disable-warning=ExperimentalWarning", "tests/**/*.test.ts"],
                            cwd=bundle, capture_output=True, text=True, timeout=120)
    assert tested.returncode == 0, tested.stdout[-3000:] + tested.stderr[-2000:]
    assert re.search(r"^ℹ pass 4$", tested.stdout, re.MULTILINE), tested.stdout[-2000:]
    checked = subprocess.run([str(PACKAGE / "node_modules" / ".bin" / "tsc"), "-p", "."], cwd=bundle,
                             capture_output=True, text=True, timeout=300)
    assert checked.returncode == 0, checked.stdout[-3000:]


@pytest.mark.skipif(not os.environ.get("MOTET_TEST_BUNDLE_BASE_NODE_IMAGE"),
                    reason="needs a local bundle-base-node (MOTET_TEST_BUNDLE_BASE_NODE_IMAGE)")
def test_run_test_and_typecheck_in_docker(tmp_path: Path) -> None:
    from motet_sdk.bundle_build import check
    from motet_sdk.bundle_build.run import run_in_containers
    from motet_sdk.bundle_build.testrun import run_tests

    bundle = _demo_copy(tmp_path)
    ran = run_in_containers(bundle, name="format_table", data={"rows": [["a", 1]], "headers": ["x", "n"]}, fresh=True)
    assert (ran.get("result") or {}).get("ok"), ran
    assert ran["result"]["data"]["table"] == "x  n\n-  -\na  1" and not ran.get("violations")
    tested = run_tests(bundle)
    assert tested["ok"] and tested["runner"] == "npm test", tested["output"][-2000:]
    assert tested["summary"]["tests"] == 2 and tested["summary"]["failures"] == 0
    report = check.run_check(bundle, check.bundle_files(bundle))
    steps = {step["name"]: step for step in report["steps"]}
    assert report["ok"] and steps["typecheck"]["ok"], report
