"""
Motet - Describe-at-publish tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    The deployer's describe run inside a built bundle image, driven end to
    end with a fake ``docker`` that records what is created, copied where
    and started: the tree must land at the path the process is told to
    describe, the container runs without a network and is removed, the
    reply's protocol is checked, and a describe that imported none of a
    bundle's command or tool modules is refused rather than stored, at the
    describe and at the publish (``_describe_hosted``). With
    ``packages_from`` the bundle image's ``/opt/bundle`` is copied into the
    describe container and given to the process as ``--packages``.

Dependencies:
    - motet_sdk.bundle_build.describe: the Docker run (faked here)
    - motet.core.bundles.deploy._describe_hosted

Usage:
    pytest tests/unit/bundles/process/test_describe.py -q
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet_sdk.bundle_runtimes import PYTHON_BOOTSTRAP
from motet_sdk.process import wire

from motet_sdk.bundle_build import describe as describe_module

from motet_sdk.bundle_build.describe import DescribeError, describe_in_image

FILES = {
    "manifest.yaml": b"format_version: '1'\ntype: tools\nnamespace: sales\nname: sales\nversion: '1.0.0'\n",
    "commands/hello.py": b"# a command\n",
    "tools/_private.py": b"# not a tool module\n",
    "config/exec.yaml": b"worker_requirements_path: worker/requirements.txt\n",
}
IMAGE = "localhost:5050/motet-bundle-worker-sales@sha256:" + "a" * 64


def _described(**overrides: Any) -> Dict[str, Any]:
    payload = {
        "bundle_id": "sales",
        "namespace": "sales",
        "sdk": {"name": "motet-sdk-python", "version": "0.5.0.dev0"},
        "protocol": {"name": wire.PROTOCOL_NAME, "version": wire.PROTOCOL_VERSION, "interface": 1},
        "commands": [{"kind": "command", "name": "sales.hello", "description": "Hi", "schema": {}}],
        "tools": [],
        "hooks": {"on_hibernate": [], "on_wake": []},
        "modules": ["bundle.sales.commands.hello"],
    }
    payload.update(overrides)
    return payload


class _Docker:
    """A fake docker CLI: records calls; the staged tree is read at copy time (the temp dir is gone after)."""

    def __init__(self, reply: Dict[str, Any], *, cp_rc: int = 0) -> None:
        self.calls: List[List[str]] = []
        self.copied: Dict[str, List[str]] = {}
        self.reply = reply
        self.cp_rc = cp_rc

    def run(self, args: List[str], *, timeout: float) -> Any:
        self.calls.append(list(args))
        verb = args[1]
        if verb == "create":
            return SimpleNamespace(returncode=0, stdout="cid123\n", stderr="")
        if verb == "cp":
            source, dest = args[2], args[3]
            staged = []
            for root, _dirs, files in os.walk(source):
                for name in files:
                    staged.append(os.path.relpath(os.path.join(root, name), source))
            self.copied[dest] = sorted(staged)
            return SimpleNamespace(returncode=self.cp_rc, stdout="", stderr="cp failed" if self.cp_rc else "")
        if verb == "start":
            return SimpleNamespace(returncode=0, stdout="noise\n" + json.dumps(self.reply) + "\n", stderr="")
        if verb == "rm":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected docker call {args}")


@pytest.fixture()
def docker(monkeypatch: pytest.MonkeyPatch) -> _Docker:
    fake = _Docker(_described())
    monkeypatch.setattr(describe_module, "_run", fake.run)
    return fake


def test_the_tree_is_copied_to_the_root_the_process_is_told_to_describe(docker: _Docker) -> None:
    described = describe_in_image(IMAGE, "sales", FILES)

    assert [c["name"] for c in described["commands"]] == ["sales.hello"]
    create = docker.calls[0]
    assert create[:4] == ["docker", "create", "--network", "none"] and IMAGE in create
    # The host of the SDK in the image's own packages, on the runtime's interpreter, isolated to those packages.
    assert create[create.index(IMAGE) + 1:] == [
        "/opt/python/3.14/bin/python3", "-I", "-S", "-c", PYTHON_BOOTSTRAP, "/opt/bundle", "motet_sdk.process.host",
        "describe", "--bundle", "/bundle/sales", "--bundle-id", "sales"]
    # One copy of the staging root, whose only child is ``sales/``, to /bundle: the tree lands at /bundle/sales.
    copies = [c for c in docker.calls if c[1] == "cp"]
    assert len(copies) == 1 and copies[0][3] == "cid123:/bundle"
    assert docker.copied["cid123:/bundle"] == sorted(f"sales/{k}" for k in FILES)
    assert docker.calls[-2][:3] == ["docker", "start", "-a"] and docker.calls[-1][:4] == ["docker", "rm", "-f", "cid123"]


def test_a_describe_that_imported_nothing_of_a_bundle_with_code_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Docker(_described(commands=[], modules=[]))
    monkeypatch.setattr(describe_module, "_run", fake.run)

    with pytest.raises(DescribeError, match="imported none of bundle 'sales'") as caught:
        describe_in_image(IMAGE, "sales", FILES)

    assert caught.value.details["code_files"] == ["commands/hello.py"]  # tools/_private.py is not a module
    assert fake.calls[-1][:3] == ["docker", "rm", "-f"], "the container is removed on refusal too"


def test_a_bundle_without_code_may_describe_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Docker(_described(commands=[], modules=[]))
    monkeypatch.setattr(describe_module, "_run", fake.run)

    described = describe_in_image(IMAGE, "sales", {"manifest.yaml": FILES["manifest.yaml"]})

    assert described["commands"] == []


def test_a_foreign_protocol_is_refused_at_describe(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Docker(_described(protocol={"name": wire.PROTOCOL_NAME, "version": 2, "interface": 1}))
    monkeypatch.setattr(describe_module, "_run", fake.run)

    with pytest.raises(DescribeError, match="v2"):
        describe_in_image(IMAGE, "sales", FILES)


_IMPORT_FAILURE = """BUNDLE_PROCESS import_failed bundle="/bundle/sales" error="ModuleNotFoundError: No module named 'structlog'"
Traceback (most recent call last):
  File "/bundle/sales/commands/hello.py", line 3, in <module>
    import structlog
ModuleNotFoundError: No module named 'structlog'
"""


def test_a_bundle_that_fails_to_import_says_which_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docs run-through, 2026-12-10: a tutorial's ``import structlog`` failed in the bundle image and the author
    saw only ``describe failed in <image> (exit 3)``."""
    fake = _Docker(_described())
    real = fake.run

    def run(args: List[str], *, timeout: float) -> Any:
        if args[1] == "start":
            fake.calls.append(list(args))
            return SimpleNamespace(returncode=3, stdout="", stderr=_IMPORT_FAILURE)
        return real(args, timeout=timeout)

    monkeypatch.setattr(describe_module, "_run", run)
    with pytest.raises(DescribeError) as caught:
        describe_in_image(IMAGE, "sales", FILES)
    assert str(caught.value) == f"describe failed in {IMAGE} (exit 3): ModuleNotFoundError: No module named 'structlog'"
    assert caught.value.details["cause"] == "ModuleNotFoundError: No module named 'structlog'"
    assert 'File "/bundle/sales/commands/hello.py", line 3' in caught.value.details["stderr_tail"]


def test_a_failed_describes_cause_is_its_import_error_else_its_last_line() -> None:
    from motet_sdk.bundle_build.describe import failure_cause

    assert failure_cause(_IMPORT_FAILURE) == "ModuleNotFoundError: No module named 'structlog'"
    # The Node host's line is the same shape; text after it (the stack) does not replace it.
    node = 'BUNDLE_PROCESS import_failed bundle="/b" error="Error: Cannot find module \'left-pad\'"\n    at import (x.js:1)\n'
    assert failure_cause(node) == "Error: Cannot find module 'left-pad'"
    assert failure_cause("exec: python3.14: not found\n\n") == "exec: python3.14: not found"
    assert failure_cause("") == ""


def test_a_failed_copy_is_a_describe_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Docker(_described(), cp_rc=1)
    monkeypatch.setattr(describe_module, "_run", fake.run)

    with pytest.raises(DescribeError, match="copying the bundle"):
        describe_in_image(IMAGE, "sales", FILES)


def test_a_publish_stores_the_described_descriptors_and_refuses_an_empty_describe(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy as deploy_module
    from motet.core.bundles import deploy_models

    fake = _Docker(_described())
    monkeypatch.setattr(describe_module, "_run", fake.run)

    stored = deploy_module._describe_hosted("sales", IMAGE, FILES)

    assert [d["name"] for d in stored["hosted_descriptors"]] == ["sales.hello"]
    assert (stored["commands"], stored["tools"]) == (["sales.hello"], [])  # describe's names are the catalog's
    assert stored["bundle_process"]["protocol"]["version"] == wire.PROTOCOL_VERSION

    empty = _Docker(_described(commands=[], modules=[]))
    monkeypatch.setattr(describe_module, "_run", empty.run)
    with pytest.raises(deploy_models.BundleDeployError, match="imported none of bundle 'sales'"):
        deploy_module._describe_hosted("sales", IMAGE, FILES)
    with pytest.raises(deploy_models.BundleDeployError, match="no worker image"):
        deploy_module._describe_hosted("sales", "", FILES)


def test_a_publish_refuses_an_image_whose_sdk_predates_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """An older SDK registers names under the bundle id and answers no namespace: nothing it describes is kept."""
    from motet.core.bundles import deploy as deploy_module
    from motet.core.bundles import deploy_models

    old = _described()
    old.pop("namespace")
    monkeypatch.setattr(describe_module, "_run", _Docker(old).run)
    with pytest.raises(deploy_models.BundleDeployError, match="publish it again with this release") as refused:
        deploy_module._describe_hosted("sales", IMAGE, FILES)
    assert refused.value.details["namespace"] == "sales"


class _DockerWithPackages(_Docker):
    """The bundle image's container (``src456``) holds ``/opt/bundle``; copying it out stages a file."""

    def __init__(self, reply: Dict[str, Any], *, read_rc: int = 0) -> None:
        super().__init__(reply)
        self.created: List[str] = []
        self.read_rc = read_rc

    def run(self, args: List[str], *, timeout: float) -> Any:
        if args[1] == "create":
            cid = "cid123" if not self.created else "src456"
            self.created.append(cid)
            self.calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout=cid + "\n", stderr="")
        if args[1] == "cp" and args[2] == "src456:/opt/bundle":
            self.calls.append(list(args))
            if self.read_rc:
                return SimpleNamespace(returncode=self.read_rc, stdout="", stderr="no such path")
            os.makedirs(os.path.join(args[3], "tabulate"), exist_ok=True)
            with open(os.path.join(args[3], "tabulate", "__init__.py"), "w") as fh:
                fh.write("# a package\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return super().run(args, timeout=timeout)


def test_a_bundles_own_packages_are_copied_in_and_given_to_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """As a seat on new goldens runs it: the new base's interpreter, the bundle image's /opt/bundle and its SDK."""
    fake = _DockerWithPackages(_described())
    monkeypatch.setattr(describe_module, "_run", fake.run)
    base = "localhost:5050/bundle-base:py3.14-new"

    describe_in_image(base, "sales", FILES, packages_from=IMAGE)

    create = fake.calls[0]
    assert create[create.index(base) + 1:][:7] == ["/opt/python/3.14/bin/python3", "-I", "-S", "-c", PYTHON_BOOTSTRAP,
                                                   "/opt/bundle", "motet_sdk.process.host"]
    source = fake.calls[[c[1] for c in fake.calls].index("create", 1)]
    assert IMAGE in source and source[:4] == ["docker", "create", "--network", "none"]
    assert fake.copied["cid123:/opt/bundle"] == ["tabulate/__init__.py"]
    removed = [c[3] for c in fake.calls if c[1] == "rm"]
    assert sorted(removed) == ["cid123", "src456"]
    assert fake.calls[-1][:4] == ["docker", "rm", "-f", "cid123"]


def test_a_bundle_image_whose_packages_cannot_be_read_fails_the_describe(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _DockerWithPackages(_described(), read_rc=1)
    monkeypatch.setattr(describe_module, "_run", fake.run)

    with pytest.raises(DescribeError, match="reading the bundle's packages"):
        describe_in_image("localhost:5050/bundle-base:new", "sales", FILES, packages_from=IMAGE)
    assert sorted(c[3] for c in fake.calls if c[1] == "rm") == ["cid123", "src456"]
    assert not any(c[1] == "start" for c in fake.calls)
