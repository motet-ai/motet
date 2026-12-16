"""
Motet - The TypeScript bundle SDK held to the interface: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet-sdk/typescript`` (npm ``@motet/sdk``) is the TypeScript side of
    the bundle-process session. These tests hold it to the same description
    the Python SDK and the runtime are held to:

    - ``src/interface.ts`` is what ``scripts/generate_interface.py`` writes
      from ``interface_v1.json`` (no Node needed);
    - the package's own tests (``node --test``) pass, the host's session
      rules among them (a cancelled call gets no reply; a caught
      suspension is still answered Suspended);
    - the package type-checks (``tsc``, after ``npm ci`` from its lockfile);
    - a frame the Python wire writes, the TypeScript wire reads and writes
      back byte for byte, attachments included;
    - the TypeScript host, run by the SDK's ``LocalRuntime`` (which checks
      every message against the description), serves a bundle whose
      command makes two dozen kinds of upcall, a tool and an event handler
      with no violation, and serves ``tests/bundles/hosted-demo-ts``;
    - the TypeScript context sends every method the description gives the
      bundle, and the host answers every method the runtime sends, so a
      method added to the description without a TypeScript side fails here;
    - ``hosted-demo-ts``'s own tests pass on the SDK's mock context, run
      as its author runs them.

    The Node tests skip when no Node new enough to run ``.ts`` files
    (22.18) is on the PATH, or when ``npm ci`` cannot install the locked
    dev dependencies (no network and no cache). One install runs at a time
    (a lock file beside the package), so parallel test workers share it.

Dependencies:
    - motet_sdk.process.wire: the Python frame the TypeScript wire must match
    - motet_sdk.local_runtime.LocalRuntime: the runtime side the TypeScript host is run against
    - tests.fixtures.typescript_sdk: Node, the locked dev dependencies, the linked package
    - node / npm on the PATH, for all but the drift check

Usage:
    pytest tests/unit/sdk/test_typescript_sdk.py -q
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from motet_sdk.process import wire
from tests.fixtures.typescript_sdk import PACKAGE, link_sdk, require_node, require_packages

pytestmark = pytest.mark.unit

_require_node = require_node
_require_packages = require_packages


def test_the_generated_interface_types_are_current() -> None:
    spec = importlib.util.spec_from_file_location("generate_interface", PACKAGE / "scripts" / "generate_interface.py")
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    expected = generator.render(generator.DESCRIPTION.read_bytes())
    assert (PACKAGE / "src" / "interface.ts").read_text(encoding="utf-8") == expected, (
        "motet-sdk/typescript/src/interface.ts is out of date: run "
        "python motet-sdk/typescript/scripts/generate_interface.py")
    assert wire.PROTOCOL_NAME in expected and f"version: {wire.PROTOCOL_VERSION}," in expected


def test_the_package_tests_pass() -> None:
    node = _require_packages()
    ran = subprocess.run([node, "--test", "--disable-warning=ExperimentalWarning", "test/**/*.test.ts"],
                         cwd=PACKAGE, capture_output=True, text=True, timeout=300)
    assert ran.returncode == 0, ran.stdout[-4000:] + ran.stderr[-2000:]
    assert re.search(r"^ℹ fail 0$", ran.stdout, re.MULTILINE), ran.stdout[-2000:]


def test_the_package_type_checks() -> None:
    _require_packages()
    checked = subprocess.run([str(PACKAGE / "node_modules" / ".bin" / "tsc"), "-p", "."],
                             cwd=PACKAGE, capture_output=True, text=True, timeout=300)
    assert checked.returncode == 0, checked.stdout[-4000:] + checked.stderr[-2000:]


_ECHO = """
import { readFileSync } from "node:fs";
import { decodeFrame, encodeFrame } from "./src/wire.ts";
const frame = readFileSync(0);
const jsonLength = frame.readUInt32BE(0);
const message = decodeFrame(frame.subarray(8, 8 + jsonLength), frame.subarray(8 + jsonLength));
process.stdout.write(encodeFrame(message));
"""


def test_a_python_frame_reads_and_writes_back_unchanged_in_typescript() -> None:
    node = _require_node()
    message = wire.request("artifacts.put", {
        "call": "c1", "name": "résumé ✓.txt", "data": b"\x00\x01binary\xff",
        "metadata": {"tags": ["a", "b"], "size": 11, "nested": {"blob": b"xyz", "ok": True, "none": None}},
    }, 41)
    encoded = wire.encode_frame(message)
    ran = subprocess.run([node, "--disable-warning=ExperimentalWarning", "--input-type=module", "-e", _ECHO],
                         cwd=PACKAGE, input=encoded, capture_output=True, timeout=60)
    assert ran.returncode == 0, ran.stderr.decode()[-2000:]
    assert ran.stdout == encoded
    header = wire.HEADER.unpack(ran.stdout[:8])
    back = wire.decode_frame(ran.stdout[8:8 + header[0]], ran.stdout[8 + header[0]:])
    assert back == message
    assert json.loads(ran.stdout[8:8 + header[0]])["params"]["data"] == {"$bytes": [0, 9]}


EXPECTED_UPCALLS = {
    "artifacts.delete", "artifacts.get_metadata", "artifacts.get_range", "artifacts.list", "artifacts.put",
    "commands.list", "compose.apply", "compose.do", "compose.join", "compose.maybe", "context.replaying",
    "conversations.list", "events.publish", "memory.recall", "memory.store", "models.infer", "models.list",
    "state.delete", "state.get", "state.keys", "state.set", "tools.execute", "tools.list",
}


def test_the_typescript_host_serves_a_bundle_under_the_local_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    node = _require_packages()
    from motet_sdk.testing import LocalRuntime

    monkeypatch.setenv("MOTET_LOCAL_BUNDLE_HOST",
                       f"{node} --disable-warning=ExperimentalWarning {PACKAGE / 'src' / 'host.ts'}")
    with LocalRuntime(PACKAGE / "test" / "fixtures" / "conform", launcher="plain", fresh=True) as rt:
        run = rt.call("conform.exercise", {"label": "blue"})
        assert run.ok, run.error
        assert run.data["label"] == "blue" and run.data["double"] == {"n": 42}
        assert run.data["join"] == [{"n": 2}, {"n": 4}] and run.data["apply"] == [{"n": 6}, {"n": 8}]
        assert run.data["maybe"][0] is None and run.data["maybe"][1]["type"] == "CallFailed"
        assert run.data["range"] == list(b"hello")
        assert {u.method for u in run.upcalls if u.outcome == "ok"} >= EXPECTED_UPCALLS
        report = rt.report()
        assert report["warnings"] == ["a warning from TypeScript"] and report["tokens"] == "tok"
        assert report["tool_output"][0]["text"] == "live line\n"
        assert report["published_events"][0]["kind"] == "conform.label_seen"

        bad = rt.call("conform.echo", {"text": ""}, kind="tool")
        assert bad.error and bad.error["name"] == "motet.bundle.CallFailed"
        assert bad.error["message"].startswith("ToolInputError: conform.echo input does not match its schema")
        missing = rt.call("conform.nope", {}, kind="command")
        assert missing.error and missing.error["name"] == "motet.bundle.NotFound"

        handled = rt.emit({"kind": "conform.label_seen", "data": {"label": "red"}, "provenance": {"publisher": "conform"}})
        assert handled and all(r.ok for r in handled), [r.error for r in handled]
        assert rt.report()["violations"] == []


REPO = Path(__file__).resolve().parents[3]
HOSTED_DEMO_TS = REPO / "tests" / "bundles" / "hosted-demo-ts"


def test_the_typescript_side_covers_every_method_of_the_description() -> None:
    spec = json.loads((REPO / "motet-sdk" / "src" / "motet_sdk" / "process" / "interface_v1.json").read_text())
    context = (PACKAGE / "src" / "context.ts").read_text(encoding="utf-8")
    host = (PACKAGE / "src" / "host.ts").read_text(encoding="utf-8")
    sent = set(re.findall(r'this\.(?:up|send)\("([a-z_.]+)"', context))
    sent |= set(re.findall(r'toWire\("([a-z_.]+)"', context)) | set(re.findall(r'upcallStream\([^,]+, "([a-z_.]+)"', context))
    sent |= set(re.findall(r'notify\("", "([a-z_.]+)"', host)) | set(re.findall(r'"(ready)", \{', host))
    answered = set(re.findall(r'case "([a-z_.]+)":', host)) | set(re.findall(r'message\.method === "([a-z_.]+)"', host))
    methods = spec["methods"]
    to_runtime = {m for m, e in methods.items() if e["direction"] in ("bundle>runtime", "both")}
    to_bundle = {m for m, e in methods.items() if e["direction"] in ("runtime>bundle", "both")}
    assert to_runtime - sent == set(), f"the TypeScript context sends none of {sorted(to_runtime - sent)}"
    assert sent - to_runtime == set(), f"the TypeScript side sends methods the description does not list: {sorted(sent - to_runtime)}"
    # more.ack is both ways: the host sends it for a streamed upcall, and streams no replies of its own to be acked.
    assert to_bundle - answered - {"more.ack"} == set(), f"the TypeScript host answers none of {sorted(to_bundle - answered)}"


def _demo_copy(tmp_path: Path) -> Path:
    """hosted-demo-ts with @motet/sdk linked in, as npm links a file: dependency."""
    bundle = tmp_path / "hosted-demo-ts"
    shutil.copytree(HOSTED_DEMO_TS, bundle, ignore=shutil.ignore_patterns("node_modules"))
    return link_sdk(bundle)


def test_hosted_demo_ts_runs_under_the_local_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = _require_packages()
    from motet_sdk.testing import LocalRuntime

    bundle = _demo_copy(tmp_path)
    monkeypatch.setenv("MOTET_LOCAL_BUNDLE_HOST",
                       f"{node} --disable-warning=ExperimentalWarning {PACKAGE / 'src' / 'host.ts'}")
    with LocalRuntime(bundle, launcher="plain", fresh=True) as rt:
        assert sorted(rt.names("command")) == ["hosted-demo-ts.format_table", "hosted-demo-ts.upcall_bench"]
        table = rt.call("hosted-demo-ts.format_table", {"rows": [["apple", 3], ["kiwi", 12]], "headers": ["fruit", "count"]})
        assert table.ok, table.error
        assert table.data["table"] == "fruit  count\n-----  -----\napple      3\nkiwi      12"
        tool = rt.call("hosted-demo-ts.table_tool", {}, kind="tool")
        assert tool.ok and tool.data["table"].startswith("name  value"), tool.error
        bench = rt.call("hosted-demo-ts.upcall_bench", {"count": 5})
        assert bench.ok and bench.data["count"] == 5 and bench.data["round_trip_median_seconds"] > 0, bench.error
        assert rt.report()["violations"] == []


def test_hosted_demo_ts_own_tests_pass_on_the_mock_context(tmp_path: Path) -> None:
    node = _require_packages()
    bundle = _demo_copy(tmp_path)
    ran = subprocess.run([node, "--test", "--disable-warning=ExperimentalWarning", "tests/**/*.test.ts"],
                         cwd=bundle, capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-2000:]
    assert re.search(r"^ℹ pass 2$", ran.stdout, re.MULTILINE), ran.stdout[-2000:]
