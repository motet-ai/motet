"""
Motet - Python Bundle Runtime Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A Python bundle runs on the platform's interpreter for its runtime and
    carries everything it imports, its SDK included, in its own packages.
    These tests hold the pieces of that rule together:

    - the isolated command a bundle process starts with
      (``motet_sdk.bundle_runtimes.python_argv``) imports from the bundle's
      packages and the standard library and from nowhere else: nothing the
      process that started it has installed, whatever its environment says;
    - the Firecracker sandbox and the Docker bundle container both start
      that command on ``/opt/python/<minor>/bin/python3``;
    - this release's SDK is packed as a wheel whose bytes are a function of
      its files, which the image build installs and the content key names;
    - the content key names the requirement set and the SDK, and no bundle,
      so bundles that ask for the same packages share an image;
    - lint and the build step take a ``motet-sdk`` requirement as a range
      this release's SDK must satisfy;
    - the scheduled re-audit keeps an image while any of the publisher's
      bundles names it, and never audits the release's own SDK by name.

Dependencies:
    - motet_sdk.bundle_runtimes, motet_sdk.bundle_build: the runtime names,
      the isolated command, the wheel, the requirement set and the key
    - motet.core.bundles.process.launcher: the sandbox and container commands
    - motet.core.bundles.bundle_lint, reaudit, bundle_registry: lint and the re-audit
    - tests.fixtures: the in-memory registry

Usage:
    pytest tests/unit/bundles/test_python_bundle_runtime.py -q

Notes:
    - The isolation test runs this interpreter in place of the platform's:
      the flags and the path are what is under test, and they hold for any
      CPython.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_lint, reaudit
from motet.core.bundles import bundle_registry as registry
from motet.core.bundles.process import launcher as launcher_mod
from motet.core.bundles.process.launcher import BwrapLauncher, LaunchSpec, container_host_argv
from motet_sdk import bundle_build as sdk_build
from motet_sdk import bundle_runtimes as runtimes
from motet_sdk._version import get_version
from motet_sdk.bundle_build.sdk_wheel import build_wheel
from tests.fixtures.bundle_installs import MemoryPackageStore
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
SDK_PACKAGE = REPO_ROOT / "motet-sdk" / "src" / "motet_sdk"
ENV_SCRIPT = SDK_PACKAGE / "bundle_build" / "build_bundle_env.py"
ISOLATED = ["/opt/python/3.14/bin/python3", "-I", "-S", "-c", runtimes.PYTHON_BOOTSTRAP, "/opt/bundle"]

PROBE = '''
import json, sys

def _importable(name):
    try:
        __import__(name)
    except ImportError:
        return False
    return True

print(json.dumps({"path": sys.path, "argv": sys.argv[1:], "file": __file__,
                  "importable": {name: _importable(name) for name in ("motet", "structlog", "pytest", "probe_dep")},
                  "flags": [sys.flags.isolated, sys.flags.no_site]}))
'''


# --- the runtimes ---


def test_python314_is_the_default_runtime_and_python311_is_none() -> None:
    assert runtimes.DEFAULT_RUNTIME == "python3.14" and runtimes.BUNDLE_RUNTIMES[0] == "python3.14"
    assert runtimes.declared_runtime({"runtime": "python3.14"}) == "python3.14"
    with pytest.raises(ValueError, match="'python3.11' is not a runtime this release runs"):
        runtimes.declared_runtime({"runtime": "python3.11"})
    assert runtimes.python_root("python3.14") == "/opt/python/3.14"
    assert runtimes.python_binary_path("python3.14") == "/opt/python/3.14/bin/python3"
    assert sdk_build.runtime_of({}) == "python3.14"


# --- the isolated bundle process ---


def test_an_isolated_process_imports_from_its_packages_and_nowhere_else(tmp_path: Path) -> None:
    """Whatever started it (this test's interpreter, with Motet and its packages installed) is out of reach."""
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "bundle_probe.py").write_text(PROBE)
    (packages / "probe_dep.py").write_text("")
    # The environment names the repository and this interpreter's packages: an isolated interpreter reads none of it.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), str(SDK_PACKAGE.parent), *sys.path])}
    argv = runtimes.python_argv("python3.14", "bundle_probe", packages=str(packages), python=sys.executable)
    ran = subprocess.run([*argv, "serve", "--slots", "2"], capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
                         timeout=60)
    assert ran.returncode == 0, ran.stderr
    seen = json.loads(ran.stdout)
    assert seen["path"][0] == str(packages)
    assert not [entry for entry in seen["path"] if "site-packages" in entry or "dist-packages" in entry]
    assert str(REPO_ROOT) not in seen["path"] and "" not in seen["path"]
    # The runtime, its dependencies and the test runner are installed for this interpreter and cannot be imported.
    assert seen["importable"] == {"motet": False, "structlog": False, "pytest": False, "probe_dep": True}
    assert seen["flags"] == [1, 1]
    # The module runs as the program: its own file, and the arguments after it.
    assert seen["file"] == str(packages / "bundle_probe.py") and seen["argv"] == ["serve", "--slots", "2"]


def test_the_isolated_command_is_the_platforms_interpreter_with_the_packages_as_its_one_path() -> None:
    assert runtimes.python_argv("python3.14", runtimes.PYTHON_HOST_MODULE) == [*ISOLATED, "motet_sdk.process.host"]
    assert runtimes.python_argv("python3.14", "m", packages="/p", python="/x/python")[:1] == ["/x/python"]
    assert runtimes.python_argv("python3.14", "m", packages="/p")[5:] == ["/p", "m"]


def test_the_sandbox_starts_the_bundles_own_host_on_the_platforms_python(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(launcher_mod.ENV_PYTHON, raising=False)
    packages = tmp_path / "packages"
    packages.mkdir()
    spec = LaunchSpec(bundle_id="sales", bundle_dir=str(tmp_path), socket_path="/run/motet/bundle/session.sock", slots=2,
                      packages=str(packages), runtime="python3.14", python=sys.executable)
    argv = BwrapLauncher(bwrap="bwrap", userns=False).argv(spec)
    tail = argv[argv.index("--") + 1:]
    assert tail[:8] == [*ISOLATED, "motet_sdk.process.host", "serve"]
    assert tail[tail.index("--packages") + 1] == "/opt/bundle"
    assert ["--ro-bind", str(packages), "/opt/bundle"] == argv[argv.index("/opt/bundle") - 2: argv.index("/opt/bundle") + 1]
    # This interpreter (the seat runtime's stand-in) is neither the one that runs nor bound in for the bundle.
    assert sys.executable not in tail
    monkeypatch.setenv(launcher_mod.ENV_PYTHON, "/custom/python3")
    tail = BwrapLauncher(bwrap="bwrap", userns=False).argv(spec)
    assert tail[tail.index("--") + 1] == "/custom/python3" and tail[tail.index("--") + 2: tail.index("--") + 4] == ["-I", "-S"]


def test_the_sandbox_starts_nothing_for_a_python_bundle_without_packages(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """No packages, no SDK of its own: the seat's interpreter and SDK are never the fallback."""
    monkeypatch.delenv(launcher_mod.ENV_PYTHON, raising=False)
    for packages in ("", str(tmp_path / "missing")):
        spec = LaunchSpec(bundle_id="sales", bundle_dir=str(tmp_path), socket_path="/run/motet/bundle/session.sock",
                          slots=2, packages=packages, runtime="python3.14")
        with pytest.raises(RuntimeError, match="carries its own SDK"):
            BwrapLauncher(bwrap="bwrap", userns=False).argv(spec)


def test_the_bundle_container_runs_its_images_own_sdk_under_its_own_init() -> None:
    host = container_host_argv("python3.14", socket_path="/run/s.sock", bundle_dir="/bundle/sales", bundle_id="sales",
                               slots=4)
    assert host[:8] == [*ISOLATED, "motet_sdk.process.host", "serve"]
    assert host[host.index("--bundle-id") + 1] == "sales" and host[host.index("--slots") + 1] == "4"
    command = runtimes.container_init_argv("python3.14", host)
    # PID 1 runs the bundle's own init as a file: nothing of the SDK or its dependencies is imported there.
    assert command[:5] == ["/opt/python/3.14/bin/python3", "-I", "-S", "/opt/bundle/motet_sdk/process/init.py", "--"]
    assert command[5:] == host
    # A Node runtime's image runs the same init file of the base's Python SDK on the Python 3.14 root.
    assert runtimes.container_init_argv("node26", ["node", "host.js"]) == [
        "/opt/python/3.14/bin/python3", "-I", "-S", "/opt/motet/sdk-python/motet_sdk/process/init.py", "--",
        "node", "host.js"]


# --- the SDK wheel ---


def _members(content: bytes) -> Dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_the_sdk_wheel_is_a_function_of_the_sdks_files() -> None:
    first, second = build_wheel(SDK_PACKAGE, "1.2.3"), build_wheel(SDK_PACKAGE, "1.2.3")
    assert first.content == second.content and first.sha256 == hashlib.sha256(first.content).hexdigest()
    assert first.filename == "motet_sdk-1.2.3-py3-none-any.whl" and first.version == "1.2.3"
    assert build_wheel(SDK_PACKAGE, "1.2.4").sha256 != first.sha256
    members = _members(first.content)
    assert "motet_sdk/__init__.py" in members and "motet_sdk/process/host.py" in members
    assert "motet_sdk/process/interface_v1.json" in members and "motet_sdk/bundle_build/bundle.Dockerfile" in members
    assert not [name for name in members if "__pycache__" in name or name.endswith((".pyc", ".pyo"))]
    with zipfile.ZipFile(io.BytesIO(first.content)) as archive:
        assert {info.compress_type for info in archive.infolist()} == {zipfile.ZIP_STORED}
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}


def test_the_sdk_wheels_metadata_names_the_sdk_and_what_it_needs() -> None:
    members = _members(build_wheel(SDK_PACKAGE, "1.2.3").content)
    metadata = members["motet_sdk-1.2.3.dist-info/METADATA"].decode().splitlines()
    assert "Name: motet-sdk" in metadata and "Version: 1.2.3" in metadata
    requires = [line.split(": ", 1)[1] for line in metadata if line.startswith("Requires-Dist: ")]
    core = [r for r in requires if "extra ==" not in r]
    assert sorted(r.split(">=")[0] for r in core) == ["pydantic", "pyyaml", "typing-extensions"]
    assert any(r.startswith("click") and r.endswith('extra == "cli"') for r in requires)
    assert "Provides-Extra: cli" in metadata
    assert b"Root-Is-Purelib: true" in members["motet_sdk-1.2.3.dist-info/WHEEL"]
    # RECORD lists every member, each with its hash but RECORD itself.
    record = dict(line.split(",", 1) for line in members["motet_sdk-1.2.3.dist-info/RECORD"].decode().splitlines())
    assert set(record) == set(members)
    assert record["motet_sdk-1.2.3.dist-info/RECORD"] == ","
    assert all(value.startswith("sha256=") for name, value in record.items() if not name.endswith("/RECORD"))


def test_this_releases_wheel_carries_its_version_and_reaches_the_build_context(tmp_path: Path) -> None:
    wheel = sdk_build.sdk_wheel()
    assert wheel.version == get_version() and wheel is sdk_build.sdk_wheel()
    sdk_build.write_context(tmp_path, b"tabulate==0.9.0\n")
    files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert files == ["build_bundle_env.py", "bundle-build.txt", "python_bytecode.py", "requirements.in",
                               f"sdk/{wheel.filename}"]
    assert (tmp_path / "sdk" / wheel.filename).read_bytes() == wheel.content
    # An exec image's context carries no SDK.
    exec_ctx = tmp_path / "exec"
    sdk_build.write_exec_context(exec_ctx, b"humanize\n", b"{}")
    assert not (exec_ctx / "sdk").exists() and (exec_ctx / "inline.json").read_bytes() == b"{}"


# --- the requirement set and the content key ---


def test_a_requirement_set_is_the_lines_that_ask_for_packages() -> None:
    for nothing in (b"", b"\n\n", b"# only a comment\n", b"   \n# a\n\t# b\n"):
        assert sdk_build.requirement_set(nothing) == b""
    assert sdk_build.requirement_set(sdk_build.requirements_of({"commands/a.py": b""})) == b""
    wanted = b"httpx>=0.27\ntabulate==0.9.0\n"
    assert sdk_build.requirement_set(b"tabulate==0.9.0\nhttpx>=0.27\n") == wanted
    assert sdk_build.requirement_set(b"# tables\ntabulate==0.9.0   # pinned\n\n  httpx>=0.27\ntabulate==0.9.0") == wanted
    assert sdk_build.requirement_set(b"tabulate==0.9.1\nhttpx>=0.27\n") != wanted


def test_a_python_images_key_names_its_content_and_no_bundle() -> None:
    def key(**changed: Any) -> str:
        material = {"requirements": sdk_build.requirement_set(b"tabulate==0.9.0\n"), "base_identity": "i" * 64,
                    "sdk_sha256": "s" * 64, **changed}
        return sdk_build.content_key(**material)

    # Two bundles with one requirement set: nothing of either enters the key.
    assert key() == key() == sdk_build.content_key(
        requirements=sdk_build.requirement_set(b"# another bundle's file\n\ntabulate==0.9.0\n"),
        base_identity="i" * 64, sdk_sha256="s" * 64)
    assert len({key(), key(sdk_sha256="t" * 64), key(base_identity="j" * 64), key(requirements=b"rich\n"),
                key(tooling="other")}) == 5
    # A Node runtime's names its bundle.
    node = {"requirements": b"lock", "base_identity": "i" * 64,
            "tooling": sdk_build.tooling_sha256(sdk_build.NODE_TOOLING_FILES)}
    assert sdk_build.content_key(bundle_id="a", **node) != sdk_build.content_key(bundle_id="b", **node)


# --- a declared motet-sdk requirement ---


def _lint(text: str) -> List[str]:
    return [e.message for e in bundle_lint._lint_requirements_lines("worker/requirements.txt", text,
                                                                    key="worker_requirements_path")
            if e.severity == "error"]


def test_lint_takes_an_sdk_range_this_release_satisfies_and_refuses_any_other() -> None:
    version = get_version()
    for line in ("motet-sdk", "motet-sdk>=0.1", "Motet_SDK >= 0.1", f"motet-sdk=={version}"):
        assert _lint(f"tabulate==0.9.0\n{line}\n") == [], line
    (other,) = _lint("motet-sdk==0.0.1\n")
    assert "motet-sdk==0.0.1" in other and f"motet-sdk {version}" in other
    (extras,) = _lint("motet-sdk[cli]\n")
    assert "without extras" in extras
    (runtime,) = _lint("motet>=1\n")
    assert "is the Motet runtime" in runtime
    # An exec image's requirements are not the bundle process's: the rule is the worker image's alone.
    assert bundle_lint._lint_requirements_lines("exec/requirements.txt", "motet-sdk==0.0.1\n",
                                                key="requirements_path") == []


@pytest.fixture(scope="module")
def env_script() -> Any:
    spec = importlib.util.spec_from_file_location("build_bundle_env_under_test", ENV_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def tools(tmp_path: Path) -> Path:
    """A tools directory whose ``python`` is this interpreter (it has ``packaging``, as the build's tools do)."""
    pytest.importorskip("packaging")
    bin_dir = tmp_path / "tools"
    bin_dir.mkdir()
    # A launcher, not a link: a link to a virtual environment's interpreter runs outside that environment.
    launcher = bin_dir / "python"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    launcher.chmod(0o755)
    return bin_dir


def test_the_build_reads_the_sdk_from_its_wheel(env_script: Any, tmp_path: Path) -> None:
    wheel = build_wheel(SDK_PACKAGE, "1.2.3")
    path = tmp_path / wheel.filename
    path.write_bytes(wheel.content)
    assert env_script.sdk_of(path) == {"name": "motet-sdk", "version": "1.2.3", "sha256": wheel.sha256}


def test_the_build_takes_the_bundles_sdk_line_as_a_range_and_resolves_the_rest(env_script: Any, tools: Path) -> None:
    sdk = {"name": "motet-sdk", "version": "1.2.3", "sha256": "s" * 64}
    text = "# tables\ntabulate==0.9.0\nmotet-sdk>=1.0  # the SDK\nMotet_SDK<2\nhttpx\n"
    own, asked = env_script.take_sdk_lines(text, sdk, tools)
    assert own == "# tables\ntabulate==0.9.0\nhttpx\n" and asked == "motet-sdk>=1.0; Motet_SDK<2"
    assert env_script.take_sdk_lines("tabulate\n", sdk, tools) == ("tabulate\n", "")
    assert env_script.take_sdk_lines("", sdk, tools) == ("", "")
    with pytest.raises(env_script.BuildFailed, match=r"ask for 'motet-sdk==0.0.1'; this release's SDK is motet-sdk 1.2.3"):
        env_script.take_sdk_lines("motet-sdk==0.0.1\n", sdk, tools)
    with pytest.raises(env_script.BuildFailed, match="without extras"):
        env_script.take_sdk_lines("motet-sdk[cli]>=1.0\n", sdk, tools)
    # A development release satisfies a range that includes it.
    assert env_script.take_sdk_lines("motet-sdk>=0.5.0.dev0\n", {**sdk, "version": "0.5.0.dev0"}, tools)[1]


def test_the_sdk_is_resolved_as_the_contexts_file_never_by_name(env_script: Any, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[List[str]] = []

    class _Proc:
        returncode = 0
        stdout = stderr = ""

    def _run(argv: List[str], **_: Any) -> Any:
        calls.append(list(argv))
        (tmp_path / "resolved.txt").write_text("tabulate==0.9.0 \\\n    --hash=sha256:aa\n")
        return _Proc()

    monkeypatch.setattr(env_script, "_run", _run)
    (tmp_path / "requirements.in").write_text("tabulate==0.9.0\n")
    wheel = tmp_path / "sdk" / "motet_sdk-1.2.3-py3-none-any.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"")
    assert "tabulate==0.9.0" in env_script.resolve(tmp_path / "tools", tmp_path, sdk_wheel=wheel)
    (argv,) = calls
    # The SDK enters as a direct reference to the file: no index is asked for anything named motet-sdk.
    assert (tmp_path / "sdk.in").read_text() == f"motet-sdk @ {wheel.resolve().as_uri()}\n"
    assert str(tmp_path / "sdk.in") in argv and "--constraint" not in argv
    assert argv[argv.index("--only-binary") + 1] == ":all:" and "--generate-hashes" in argv
    # An exec image's resolution is constrained to its stack's packages and carries no SDK.
    calls.clear()
    env_script.resolve(tmp_path / "tools", tmp_path)
    assert "--constraint" in calls[0] and str(tmp_path / "sdk.in") not in calls[0]
    # The SDK's own entry never joins the hash-pinned install list: it is installed from the file.
    entries = env_script.split_entries(f"motet-sdk @ {wheel.as_uri()} \\\n    --hash=sha256:bb\n"
                                       "tabulate==0.9.0 \\\n    --hash=sha256:aa\n")
    assert env_script.bundle_only(entries, {env_script.SDK_NAME: ""}) == ["tabulate==0.9.0 \\\n    --hash=sha256:aa"]


# --- the re-audit of a shared image ---


def _package(redis: MemoryRedis, name: str, version: str, exec_meta: Dict[str, Any]) -> None:
    registry.publish_package(redis, owner="acme", name=name, bundle_version=version,
                             artifact_bytes=f"{name}{version}".encode(), manifest_version=version,
                             catalog={"exec": exec_meta}, store=MemoryPackageStore())


def test_the_reaudit_keeps_a_shared_image_while_any_bundle_names_it_and_skips_the_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = MemoryRedis()
    published: List[Dict[str, Any]] = []
    monkeypatch.setattr("motet.core.workers.events.safe_publish", lambda event: published.append(event))
    key = "k" * 64
    build = {"packages": ["motet-sdk==0.5.0", "pydantic==2.14.3", "tabulate==0.9.0"], "findings": [],
             "runtime": "python3.14", "sdk": {"name": "motet-sdk", "version": "0.5.0", "sha256": "s" * 64}}
    # Built for bundle "sales", whose versions no longer name it; "billing" still runs on it.
    registry.put_image(redis, "acme", key, {"bundle_id": "sales", "bundle_version": "1.0.0",
                                             "worker_image_ref": "reg/motet-bundle-worker-python3.14@sha256:" + "a" * 64,
                                             "worker_build": build})
    _package(redis, "sales", "2.0.0", {"worker_content_key": "o" * 64})
    _package(redis, "billing", "1.0.0", {"worker_content_key": key})
    audited: List[List[str]] = []

    def audit(packages: List[str], **_: Any) -> List[Dict[str, Any]]:
        audited.append(list(packages))
        return [{"package": "tabulate", "version": "0.9.0", "id": "GHSA-1", "aliases": [], "fix_versions": ["0.9.1"],
                 "severity": ["HIGH"]}]

    summary = reaudit.reaudit_images(redis, audit=audit, now=10.0)
    assert summary["images"] == 1 and summary["dropped"] == 0 and summary["fixable"] == 1
    assert registry.get_image(redis, "acme", key)["audit"]["at"] == 10.0
    # The release's own SDK is no index's package: a namesake's findings are not its.
    assert audited == [["pydantic==2.14.3", "tabulate==0.9.0"]]
    # The notice names a bundle that runs the image, and every version that does.
    (event,) = published
    assert event["data"]["bundle_id"] == "billing" and event["data"]["content_key"] == key
    assert [(v["bundle_id"], v["bundle_version"]) for v in event["data"]["versions"]] == [("billing", "1.0.0")]

    # Once no version of any of the publisher's bundles names it, it goes.
    assert registry.delete_package(redis, "acme", "billing", "1.0.0", store=MemoryPackageStore())
    summary = reaudit.reaudit_images(redis, audit=audit, now=20.0)
    assert summary["dropped"] == 1 and registry.list_images(redis, "acme") == []
