"""
Motet SDK - The runtime a hosted bundle's code runs on

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    A hosted (``tools``) bundle names the runtime its bundle process runs
    on in ``config/exec.yaml``::

        runtime: python3.14

    A runtime is a language and a version: the interpreter the bundle
    process starts and the base the bundle's worker image is built on.
    ``BUNDLE_RUNTIMES`` lists the ones this release runs: ``python3.14``
    (the Python SDK on the platform's CPython) and ``node26`` (the
    TypeScript SDK ``@motet/sdk`` on the platform's Node). A bundle that
    names none, or ships no ``config/exec.yaml``, runs on
    ``DEFAULT_RUNTIME``.

    The platform owns one interpreter per runtime: a Python root per minor
    at ``/opt/python/<minor>`` (``python_root``, ``python_binary_path``)
    and a Node build per major at ``/opt/node/<major>``
    (``node_binary_path``). A runtime supplies the interpreter and nothing
    a bundle imports: a bundle carries its own SDK and every package it
    uses in its packages (``PACKAGES_PATH`` in its image, the packages disk
    on a Firecracker seat). ``python_argv`` is how a Python runtime starts
    a module of the bundle's packages: the platform's interpreter isolated
    (``-I -S``: no environment variables, no site-packages) with the
    packages as the only path entry beside the standard library, so
    nothing of whatever started it can be imported.

    Each runtime has its own base image, named from the ``bundle-base`` ref
    by ``base_repository`` and ``base_tag``: ``bundle-base:py3.14-<tag>``
    (the interpreter only) for ``python3.14``, ``bundle-base-node:26-<tag>``
    for ``node26``: every base's tag starts with its runtime's prefix.

    A Node runtime's container runs its init (PID 1) and the developer
    loop's stand-in on Python: ``NODE_BASE_PYTHON_RUNTIME``'s root, with
    the Python SDK and its dependencies at ``NODE_BASE_PYTHON_PACKAGES``
    in the Node base, started isolated like a Python bundle's process.

    A Python runtime's bundle names what it imports beyond the SDK in
    ``worker_requirements_path``; a Node runtime's names its locked npm
    dependencies (``worker_lockfile_path: package-lock.json``, beside its
    ``package.json``).

    The platform's lint, ``motet bundle check`` and the catalog read
    the field through ``declared_runtime``. Publish records the runtime on
    the version as the catalog's ``exec.runtime``, and the package listing
    shows it per version.

Dependencies:
    - Python standard library only, so the bundle process and the lint
      can both import it

Usage:
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, declared_runtime

    declared_runtime({"runtime": "python3.14"})   # "python3.14"
    declared_runtime({})                          # None: the bundle names none, so it runs on DEFAULT_RUNTIME
    declared_runtime({"runtime": "node22"})       # ValueError: not a runtime this release runs
    runtime_language("node26")                    # "node"
    node_major("node26")                          # "26"
    node_binary_path("node26")                    # "/opt/node/26/bin/node"
    base_tag("node26"), base_tag("python3.14")    # "26", "py3.14"
    python_root("python3.14")                     # "/opt/python/3.14"
    python_binary_path("python3.14")              # "/opt/python/3.14/bin/python3"
    python_argv("python3.14", PYTHON_HOST_MODULE) # the isolated command that runs the bundle's own SDK host
    node_flags(512)                               # the flags a Node bundle process starts with

Notes:
    - ``declared_runtime`` raises ``ValueError`` with the cause for a value
      it cannot read or a runtime this release does not run; lint reports
      it and publish refuses the bundle.
    - Only a ``tools`` bundle has a bundle process, so only its exec
      config may name a runtime (``bundle_types``' exec keys by type).
    - Another Python minor is an entry in ``BUNDLE_RUNTIMES`` and a root at
      ``/opt/python/<minor>``; another Node major is an entry and a build at
      ``/opt/node/<major>``: every lookup here is keyed by the name.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Tuple

RUNTIME_KEY = "runtime"
# The runtimes this release runs a bundle process on; the first is the default.
BUNDLE_RUNTIMES: Tuple[str, ...] = ("python3.14", "node26")
DEFAULT_RUNTIME = BUNDLE_RUNTIMES[0]
LANGUAGE_PYTHON = "python"
LANGUAGE_NODE = "node"
# Where the platform's Node is, one build per major (/opt/node/26/bin/node), in
# that major's bundle-base-node and on a bundle seat.
NODE_ROOT = "/opt/node"
# Where the platform's Python roots are, one per minor (/opt/python/3.14/bin/python3):
# the interpreter and its standard library, in that minor's bundle-base and on a bundle seat.
PYTHON_ROOT = "/opt/python"
# A bundle's own packages: in its image, and where a seat binds its packages disk.
PACKAGES_PATH = "/opt/bundle"
# The Python SDK's bundle process and the bundle container's init, run from the bundle's packages.
PYTHON_HOST_MODULE = "motet_sdk.process.host"
PYTHON_INIT_FILE = "motet_sdk/process/init.py"
# What an isolated interpreter runs: argv[1] is the one path entry beside the standard library, argv[2] the module.
PYTHON_BOOTSTRAP = ("import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
                    "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)")
# A runtime's base image is found beside bundle-base: the language's repository
# and the runtime's tag prefix (bundle-base-node:26-<tag>).
BASE_REPOSITORIES = {LANGUAGE_PYTHON: "bundle-base", LANGUAGE_NODE: "bundle-base-node"}
# What a Node runtime's container runs its init and the developer loop's stand-in
# on: this Python runtime's root, with the Python SDK and its dependencies here.
NODE_BASE_PYTHON_RUNTIME = "python3.14"
NODE_BASE_PYTHON_PACKAGES = "/opt/motet/sdk-python"
# A Node runtime's locked dependencies, named in config/exec.yaml (npm lockfile v3).
LOCKFILE_KEY = "worker_lockfile_path"
PACKAGE_JSON = "package.json"


def runtime_language(runtime: Optional[str]) -> str:
    """``node`` for a Node runtime (``node26``), else ``python``: which SDK and host the bundle process runs."""
    return LANGUAGE_NODE if str(runtime or "").strip().startswith(LANGUAGE_NODE) else LANGUAGE_PYTHON


def node_major(runtime: Optional[str]) -> str:
    """The Node major a Node runtime names (``"26"`` for ``node26``); "" for any other runtime."""
    name = str(runtime or "").strip()
    return name[len(LANGUAGE_NODE):] if runtime_language(name) == LANGUAGE_NODE else ""


def node_binary_path(runtime: Optional[str]) -> str:
    """The platform's Node binary for a Node runtime (``/opt/node/26/bin/node``); "" for any other runtime."""
    major = node_major(runtime)
    return f"{NODE_ROOT}/{major}/bin/node" if major else ""


def python_minor(runtime: Optional[str]) -> str:
    """The Python minor a Python runtime names (``"3.14"`` for ``python3.14``); "" for any other runtime."""
    name = str(runtime or "").strip()
    return name[len(LANGUAGE_PYTHON):] if name.startswith(LANGUAGE_PYTHON) else ""


def python_root(runtime: Optional[str]) -> str:
    """The platform's root for a Python runtime (``/opt/python/3.14``); "" for any other runtime."""
    minor = python_minor(runtime)
    return f"{PYTHON_ROOT}/{minor}" if minor else ""


def python_binary_path(runtime: Optional[str]) -> str:
    """The platform's interpreter for a Python runtime (``/opt/python/3.14/bin/python3``); "" for any other runtime."""
    root = python_root(runtime)
    return f"{root}/bin/python3" if root else ""


def python_argv(runtime: Optional[str], module: str, *, packages: str = PACKAGES_PATH, python: str = "") -> List[str]:
    """The command that runs ``module`` of a Python bundle's packages on the runtime's interpreter.

    The interpreter is isolated (``-I``: no ``PYTHON*`` variables, no user
    site, no working directory on the path) and skips ``site`` (``-S``: no
    site-packages), and ``packages`` is the one path entry before the
    standard library: the module, the SDK and everything it imports come
    from the bundle's own packages or not at all. ``python`` names another
    interpreter binary than the platform's.
    """
    return [python or python_binary_path(runtime), "-I", "-S", "-c", PYTHON_BOOTSTRAP, packages, module]


def container_init_argv(runtime: Optional[str], host_argv: List[str], *, packages: str = PACKAGES_PATH) -> List[str]:
    """A bundle container's command: the init (PID 1) that keeps ``host_argv`` running.

    A Python runtime runs the init of the bundle's own SDK as a file
    (``PYTHON_INIT_FILE`` under ``packages``, standard library only), on the
    isolated interpreter, so PID 1 imports nothing of the SDK or its
    dependencies. A Node runtime's runs the same file of the base's Python SDK
    (``NODE_BASE_PYTHON_PACKAGES``) on ``NODE_BASE_PYTHON_RUNTIME``'s interpreter.
    """
    if runtime_language(runtime) == LANGUAGE_NODE:
        runtime, packages = NODE_BASE_PYTHON_RUNTIME, NODE_BASE_PYTHON_PACKAGES
    return [python_binary_path(runtime), "-I", "-S", f"{packages}/{PYTHON_INIT_FILE}", "--", *host_argv]


def base_repository(runtime: Optional[str]) -> str:
    """The repository a runtime's base image is in: ``bundle-base``, or ``bundle-base-node`` for a Node runtime."""
    return BASE_REPOSITORIES[runtime_language(runtime)]


def base_tag(runtime: Optional[str]) -> str:
    """The tag a runtime's base image carries before the release's: ``26`` for ``node26``, ``py3.14`` for
    ``python3.14``."""
    name = str(runtime or "").strip() or DEFAULT_RUNTIME
    return node_major(name) or f"py{python_minor(name)}"


def node_flags(memory_mib: int = 0) -> List[str]:
    """The flags a Node bundle process starts with: no ``__proto__``, a ``gc()`` the host runs before a snapshot,
    and with a memory limit a heap of three quarters of it, so V8 collects before the limit kills the process."""
    flags = ["--disable-warning=ExperimentalWarning", "--disable-proto=throw", "--expose-gc"]
    if memory_mib > 0:
        flags.append(f"--max-old-space-size={max(64, memory_mib * 3 // 4)}")
    return flags


def declared_runtime(exec_config: Mapping[str, Any]) -> Optional[str]:
    """The ``runtime`` a ``config/exec.yaml`` names, or None when it names none; ValueError with the cause."""
    raw = exec_config.get(RUNTIME_KEY)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{RUNTIME_KEY} must be a runtime name, e.g. {DEFAULT_RUNTIME}")
    name = raw.strip()
    if name not in BUNDLE_RUNTIMES:
        raise ValueError(f"{RUNTIME_KEY} {name!r} is not a runtime this release runs; use {', '.join(BUNDLE_RUNTIMES)}")
    return name
