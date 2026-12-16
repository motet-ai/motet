"""
Motet - Bundle process launcher

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    How a bundle seat's runtime starts its bundle process on each backend.
    The process is the host of the bundle's own SDK, from the bundle's
    packages, on the platform's interpreter for the bundle's runtime, with
    the session socket, the bundle's directory, its id and the seat's
    slots; what differs is the sandbox around it:

    - ``bwrap`` (a Firecracker guest): bubblewrap with the platform's
      interpreter for the runtime (``/opt/python/<minor>``,
      ``/opt/node/<major>``) and the bundle's packages bound read-only, the
      seat runtime's own interpreter and packages hidden, the bundle's
      code at ``/bundle/<id>`` read-only, the socket directory bound
      read-write, tmpfs for ``/tmp`` and ``/home``, new PID, IPC and UTS
      namespaces, a new session, every capability dropped and, when the
      guest kernel allows it, a user namespace with the process as
      ``nobody``. The process starts inside a cgroup with a memory and a
      process limit (bwrap is exec'd from a shell that joined it first),
      and does not start when the cgroup cannot be set up.
    - ``attach`` (Docker): nothing to start. The bundle container's init
      starts the process against the shared socket directory; the runtime
      listens, and follows ``bundle-output.log`` there (``OutputFollower``)
      for the bundle's own lines.
    - ``plain`` (tests, an operator's shell): a plain subprocess on this
      interpreter and its SDK.

    ``MOTET_BUNDLE_PROCESS_LAUNCHER`` names the launcher; a Firecracker
    bundle seat sets ``bwrap`` at its wake, the Docker backend sets
    ``attach`` in the runtime container's environment, and nothing set
    means ``plain``. ``MOTET_BUNDLE_PROCESS_SOCKET_DIR`` names the socket
    directory: the guest sets ``/run/motet/bundle``, the Docker pair its
    shared volume, and nothing set means a directory under the platform's
    temp directory.

Dependencies:
    - subprocess: the process and its output (stdout merged into stderr), forwarded to the log
    - motet.core.seat.tenant_log: the bundle's own lines, to the tenant's seat logs
    - motet_sdk.process.host.OUTPUT_MARKER: how the process tags a line its bundle code wrote

Usage:
    launcher = launcher_for(os.environ)
    handle = launcher.start(spec)     # a Launched, or None for attach
    handle.alive(); handle.stop()

Notes:
    - The launcher never reads the bundle's code; it only binds paths.
    - The spec's ``runtime`` picks the host. For a Python runtime
      (``python3.14``) it is ``motet_sdk.process.host`` of the SDK in the
      bundle's packages, on the platform's interpreter
      (``python_binary``: ``MOTET_BUNDLE_PYTHON``, else
      ``/opt/python/<minor>/bin/python3``) isolated to those packages
      (``motet_sdk.bundle_runtimes.python_argv``: ``-I -S``, the packages
      the one path entry beside the standard library), so nothing the seat
      runtime has installed, its SDK included, can be imported; bwrap also
      covers the seat runtime's prefix with an empty tmpfs. A bundle seat
      with no packages starts no process. For a Node runtime
      (``node26``) it is the TypeScript host of the bundle's own ``@motet/sdk``
      (``node_host_entry``: its ``./host`` export under the packages'
      ``node_modules``, or ``MOTET_BUNDLE_NODE_HOST``) on the platform's
      Node (``node_binary``: ``MOTET_BUNDLE_NODE``, else
      ``/opt/node/<major>/bin/node``, else the PATH's), with
      ``--disable-proto=throw``, ``--expose-gc``, a heap of three quarters of
      the memory limit, and ``NODE_USE_ENV_PROXY=1`` (``host_env``).
    - Output: a line the bundle's code wrote arrives tagged with its stream
      and call (``OUTPUT_MARKER``) and goes to the seat's tenant log with
      that command id; anything else but the process's own protocol lines
      (a child, the interpreter) goes to the tenant log as the bundle's
      stderr, with no command. The bundle's lines are content: they never
      reach the runtime's log or the console. A ``BUNDLE_PROCESS`` or
      ``BUNDLE_INIT`` line is the process's own and goes to the runtime's
      log only. The last 40 lines are kept in memory (``stderr_tail``) for
      a start failure's error and the exit summary's exception type.
    - Every process is forked on one long-lived thread (``_Spawner``):
      bwrap's ``--die-with-parent`` kills the sandbox when the forking
      *thread* exits, and reloads and crash restarts run on threads that end.
    - Limits: ``MOTET_BUNDLE_PROCESS_MEMORY_MIB`` (default 512, 0 for
      none) and ``MOTET_BUNDLE_PROCESS_PIDS_MAX`` (default 256) through the
      cgroup ``/sys/fs/cgroup/motet-bundle``. Without a writable cgroup the
      bwrap launcher refuses to start the process unless
      ``MOTET_BUNDLE_PROCESS_LIMITS_REQUIRED=0``. A bundle seat's start sets
      the memory from its size class (the class less the runtime's
      reserve); on the Docker pair ``container_host_argv`` takes it as
      ``memory_mib`` for a Node heap.
"""

from __future__ import annotations

import json
import re
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

from motet.core.utils.env import env_flag, env_int
from motet_sdk.bundle_build import PACKAGES_PATH
from motet_sdk.process.host import OUTPUT_MARKER
from motet_sdk.process.init import OUTPUT_FILE_NAME

logger = structlog.get_logger(__name__)

ENV_LAUNCHER = "MOTET_BUNDLE_PROCESS_LAUNCHER"
ENV_SOCKET_DIR = "MOTET_BUNDLE_PROCESS_SOCKET_DIR"
ENV_MEMORY_MIB = "MOTET_BUNDLE_PROCESS_MEMORY_MIB"
ENV_PIDS_MAX = "MOTET_BUNDLE_PROCESS_PIDS_MAX"
ENV_USERNS = "MOTET_BUNDLE_PROCESS_USERNS"
ENV_LIMITS_REQUIRED = "MOTET_BUNDLE_PROCESS_LIMITS_REQUIRED"
ENV_PACKAGES = "MOTET_BUNDLE_PROCESS_PACKAGES"
ENV_NODE = "MOTET_BUNDLE_NODE"
ENV_PYTHON = "MOTET_BUNDLE_PYTHON"
ENV_NODE_HOST = "MOTET_BUNDLE_NODE_HOST"
# The platform's Node, one build per major (/opt/node/26/bin/node).
NODE_ROOT = "/opt/node"
# Mirrors motet_sdk.process.egress (the runtime does not import the SDK's process package here).
ENV_EGRESS_SOCKET = "MOTET_BUNDLE_EGRESS_SOCKET"
ENV_EGRESS_PORT = "MOTET_BUNDLE_EGRESS_PORT"
EGRESS_PORT = 18080
LAUNCHER_BWRAP = "bwrap"
LAUNCHER_ATTACH = "attach"
LAUNCHER_PLAIN = "plain"
# A seat sets the directory (the guest under /run/motet, the Docker pair its
# shared volume); anywhere else it is under the platform's temp directory.
DEFAULT_SOCKET_DIR = os.path.join(tempfile.gettempdir(), "motet-bundle")
GUEST_SOCKET_DIR = "/run/motet/bundle"
DEFAULT_MEMORY_MIB = 512
DEFAULT_PIDS_MAX = 256
CGROUP_ROOT = "/sys/fs/cgroup"
CGROUP_NAME = "motet-bundle"
SANDBOX_BUNDLE_ROOT = "/bundle"
SANDBOX_PACKAGES = PACKAGES_PATH
SANDBOX_SOCKET_DIR = "/run/motet"
STOP_GRACE_S = 5.0
NOBODY_UID = 65534


def runtime_language(runtime: str) -> str:
    """``node`` for a Node runtime (``node26``), else ``python``: which host the process runs."""
    return "node" if str(runtime or "").strip().startswith("node") else "python"


def node_binary(runtime: str) -> str:
    """The Node a runtime runs: ``MOTET_BUNDLE_NODE``, else the platform's ``/opt/node/<major>``, else the PATH's."""
    explicit = (os.environ.get(ENV_NODE) or "").strip()
    if explicit:
        return explicit
    major = str(runtime or "").strip()[len("node"):]
    platform_node = os.path.join(NODE_ROOT, major, "bin", "node")
    if major and os.path.exists(platform_node):
        return platform_node
    return shutil.which("node") or "node"


def python_binary(runtime: str) -> str:
    """The Python a runtime runs: ``MOTET_BUNDLE_PYTHON``, else the platform's ``/opt/python/<minor>/bin/python3``."""
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, python_binary_path

    return (os.environ.get(ENV_PYTHON) or "").strip() or python_binary_path(str(runtime or "").strip() or DEFAULT_RUNTIME)


def node_host_relative(packages: str) -> str:
    """The TypeScript host's path inside a Node bundle's packages: its own ``@motet/sdk``'s ``./host`` export.

    Read from ``<packages>/node_modules/@motet/sdk/package.json``; the packed
    SDK's ``node_modules/@motet/sdk/dist/host.js`` when it cannot be read.
    """
    sdk = os.path.join("node_modules", "@motet", "sdk")
    entry = "dist/host.js"
    try:
        with open(os.path.join(packages or "", sdk, "package.json"), encoding="utf-8") as fh:
            exports = json.load(fh).get("exports") or {}
        host = exports.get("./host") if isinstance(exports, dict) else None
        if isinstance(host, dict):
            host = host.get("default")
        if isinstance(host, str) and host:
            entry = host
    except (OSError, ValueError) as exc:
        logger.warning("bundle_process_node_host_unread", packages=packages, error=str(exc))
    return os.path.normpath(os.path.join(sdk, entry))


def node_host_entry(packages: str) -> str:
    """The TypeScript host a Node bundle runs: ``MOTET_BUNDLE_NODE_HOST``, else its own ``@motet/sdk``'s ``./host``.

    A TypeScript bundle carries its SDK in its packages (``node_modules/@motet/sdk``), so the host is the one the
    bundle was built and tested with.
    """
    explicit = (os.environ.get(ENV_NODE_HOST) or "").strip()
    return explicit or os.path.join(packages or "", node_host_relative(packages))


def node_flags(memory_mib: Optional[int] = None) -> List[str]:
    """The flags a Node bundle process starts with: no proto, a gc() the host runs before a snapshot, and a heap
    below its memory limit (``memory_mib``, else ``MOTET_BUNDLE_PROCESS_MEMORY_MIB``) so V8 collects before the
    cgroup kills it."""
    flags = ["--disable-warning=ExperimentalWarning", "--disable-proto=throw", "--expose-gc"]
    if memory_mib is None:
        memory_mib = env_int(ENV_MEMORY_MIB, DEFAULT_MEMORY_MIB)
    if memory_mib > 0:
        flags.append(f"--max-old-space-size={max(64, memory_mib * 3 // 4)}")
    return flags


def runtime_env(runtime: str) -> Dict[str, str]:
    """What a runtime's host needs in its environment: Node routes fetch, http and https by HTTP(S)_PROXY only
    with ``NODE_USE_ENV_PROXY=1``."""
    return {"NODE_USE_ENV_PROXY": "1"} if runtime_language(runtime) == "node" else {}


def container_host_argv(runtime: str, *, socket_path: str, bundle_dir: str, bundle_id: str, slots: int,
                        packages: str = PACKAGES_PATH, memory_mib: Optional[int] = None) -> List[str]:
    """The serve command inside a bundle image (the Docker seat's bundle container): the host of the SDK in the
    image's packages, on the platform's interpreter for the runtime. A Python runtime's is isolated to those
    packages (``python_argv``); a Node runtime's heap is sized to the container's ``memory_mib``."""
    serve = ["serve", "--socket", socket_path, "--bundle", bundle_dir, "--bundle-id", bundle_id,
             "--slots", str(max(1, int(slots)))]
    if runtime_language(runtime) == "node":
        from motet_sdk.bundle_build import NODE_HOST_ENTRY
        from motet_sdk.bundle_runtimes import node_binary_path

        return [node_binary_path(runtime), *node_flags(memory_mib), os.path.join(packages, NODE_HOST_ENTRY), *serve,
                "--packages", packages]
    from motet_sdk.bundle_runtimes import PYTHON_HOST_MODULE, python_argv

    return [*python_argv(runtime, PYTHON_HOST_MODULE, packages=packages), *serve]


@dataclass
class LaunchSpec:
    """What the process needs: where the socket is, what to serve, how many threads, which runtime."""

    bundle_id: str
    bundle_dir: str
    socket_path: str
    slots: int
    packages: str = ""
    python: str = ""
    runtime: str = ""

    @property
    def interpreter(self) -> str:
        """The interpreter binary the process runs: the platform's for the runtime; for a Python runtime under the
        plain launcher (``python`` given, or no platform interpreter named) this one."""
        if runtime_language(self.runtime) == "node":
            return node_binary(self.runtime)
        return self.python or python_binary(self.runtime) or sys.executable

    def host_argv(self, *, socket_path: str, bundle_dir: str, packages: str, isolated: bool = False) -> List[str]:
        """The host's command. ``isolated`` (a seat's sandbox) runs a Python runtime's host from ``packages`` alone
        on the platform's interpreter; without it the host is this interpreter's SDK."""
        serve = ["serve", "--socket", socket_path, "--bundle", bundle_dir, "--bundle-id", self.bundle_id,
                 "--slots", str(max(1, int(self.slots)))]
        if packages:
            serve += ["--packages", packages]
        if runtime_language(self.runtime) == "node":
            # The host is read from the real packages; ``packages`` may be where a sandbox binds them.
            explicit = (os.environ.get(ENV_NODE_HOST) or "").strip()
            entry = explicit or os.path.join(packages or self.packages, node_host_relative(self.packages or packages))
            return [self.interpreter, *node_flags(), entry, *serve]
        if isolated:
            from motet_sdk.bundle_runtimes import PYTHON_HOST_MODULE, python_argv

            if not packages:
                raise RuntimeError(
                    f"bundle '{self.bundle_id}' has no packages here: a {self.runtime or 'Python'} bundle carries its "
                    "own SDK in its packages, and the seat's interpreter and SDK are never the bundle's")
            return [*python_argv(self.runtime, PYTHON_HOST_MODULE, packages=packages, python=python_binary(self.runtime)),
                    *serve]
        return [self.python or sys.executable, "-m", "motet_sdk.process.host", *serve]

    def host_env(self) -> Dict[str, str]:
        """What the runtime's host needs in its environment (``runtime_env``)."""
        return runtime_env(self.runtime)


class Launched:
    """A started process: liveness, exit code, stop."""

    def __init__(self, process: subprocess.Popen, *, log: Callable[[str], None]) -> None:
        self.process = process
        self.started_at = time.monotonic()
        self._log = log
        self.stderr_tail: List[str] = []
        self._pump = threading.Thread(target=self._pump_stderr, daemon=True, name=f"bundle-stderr-{process.pid}")
        self._pump.start()

    @property
    def pid(self) -> int:
        return int(self.process.pid)

    def _pump_stderr(self) -> None:
        """The process's output (stdout merged into stderr): the bundle's to the tenant's seat log, its protocol lines to the runtime's log."""
        stream = self.process.stdout if self.process.stdout is not None else self.process.stderr
        if stream is None:
            return
        for raw in iter(stream.readline, b""):
            line, content = route_output_line(raw.decode("utf-8", "replace").rstrip())
            if not line:
                continue
            self.stderr_tail.append(line)
            del self.stderr_tail[:-40]
            if not content:
                self._log(line)

    def alive(self) -> bool:
        return self.process.poll() is None

    def drain_output(self, timeout: float) -> None:
        """Wait up to ``timeout`` for the output pump to read what an exited process wrote."""
        self._pump.join(timeout)

    def exit_code(self) -> Optional[int]:
        return self.process.poll()

    def wait(self, timeout: Optional[float]) -> Optional[int]:
        try:
            return self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self, grace: float = STOP_GRACE_S) -> None:
        if not self.alive():
            return
        try:
            os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                self.process.terminate()
            except OSError:
                return
        if self.wait(grace) is None:
            try:
                os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    self.process.kill()
                except OSError:
                    pass
            self.wait(2.0)


def route_output_line(line: str) -> Tuple[str, bool]:
    """One line of the bundle process's output: ``(text, content)``; content (the bundle's) goes to the tenant's seat log.

    A line that is not content is the process's own protocol line, for the runtime's log.
    """
    from motet.core.seat import tenant_log

    if not line:
        return "", False
    if line.startswith(OUTPUT_MARKER):
        # The bundle's code wrote it (print, logging, a traceback), tagged with its call.
        try:
            entry = json.loads(line[len(OUTPUT_MARKER):])
        except ValueError:
            entry = {"line": line, "stream": "stderr"}
        text = str(entry.get("line") or "")
        tenant_log.emit(text, source="bundle", stream=str(entry.get("stream") or "stdout"),
                        command_id=entry.get("command_id") or None)
        return text, True
    if line.startswith(("BUNDLE_PROCESS ", "BUNDLE_INIT ")):
        return line, False
    # Written below Python (a child process, the interpreter itself): still the bundle's.
    tenant_log.emit(line, source="bundle", stream="stderr")
    return line, True


_INIT_EXIT = re.compile(r"^BUNDLE_INIT exited code=(-?\d+)")


class OutputFollower:
    """Docker: reads what the bundle container's init appends to the shared output file (from its end)."""

    POLL_S = 0.5

    def __init__(self, path: str, *, log: Callable[[str], None], bundle_id: str = "") -> None:
        self.path = path
        self.bundle_id = bundle_id
        self.tail: List[str] = []
        self._log = log
        self.offset: Optional[int] = None
        self.inode: Optional[int] = None
        self._partial = b""

    def poll(self) -> int:
        """Route what was appended since the last poll; how many lines. A file moved aside starts again at 0."""
        try:
            stat = os.stat(self.path)
        except OSError:
            return 0
        size = stat.st_size
        if self.offset is None:
            self.offset, self.inode = size, stat.st_ino  # lines from before the runtime attached went to the container log only
            return 0
        if stat.st_ino != self.inode or size < self.offset:
            self.offset, self.inode, self._partial = 0, stat.st_ino, b""
        if size == self.offset:
            return 0
        with open(self.path, "rb") as handle:
            handle.seek(self.offset)
            data = handle.read(size - self.offset)
        self.offset += len(data)
        *lines, self._partial = (self._partial + data).split(b"\n")
        for raw in lines:
            text, content = route_output_line(raw.decode("utf-8", "replace").rstrip())
            if not text:
                continue
            if content:
                self.tail.append(text)
                del self.tail[:-40]
                continue
            exited = _INIT_EXIT.match(text)
            if exited:
                # The container's process died: the exit summary is the only line about it that reaches a log.
                from motet.core.seat import tenant_log

                text = tenant_log.emit_process_exit(f"bundle process {self.bundle_id}", int(exited.group(1)), self.tail)
                self.tail.clear()
            self._log(text)
        return len(lines)

    def run(self) -> None:
        while True:
            try:
                self.poll()
            except Exception as exc:  # never stops the runtime
                self._log(f"bundle output not read: {exc}")
            time.sleep(self.POLL_S)


_followers: Dict[str, OutputFollower] = {}
_followers_lock = threading.Lock()


def follow_output(path: str, *, log: Callable[[str], None], bundle_id: str = "") -> OutputFollower:
    """One follower thread per output file for the runtime's life.

    The runtime creates the file, writable by anyone: the bundle process's
    user cannot create files in the pair's socket directory.
    """
    try:
        if not os.path.exists(path):
            with open(path, "ab"):
                pass
        os.chmod(path, 0o666)
    except OSError as exc:
        log(f"bundle output file not prepared: {exc}")
    with _followers_lock:
        follower = _followers.get(path)
        if follower is None:
            follower = _followers[path] = OutputFollower(path, log=log, bundle_id=bundle_id)
            follower.poll()  # from the file's end now
            threading.Thread(target=follower.run, daemon=True, name="bundle-output-follow").start()
        return follower


class Launcher:
    """Base: ``start`` returns a Launched, or None when another init owns the process (attach)."""

    name = "base"
    owns_process = True
    # The process has no network of its own: the runtime serves its egress proxy.
    network_isolated = False

    def start(self, spec: LaunchSpec, *, log: Callable[[str], None]) -> Optional[Launched]:  # pragma: no cover - abstract
        raise NotImplementedError


class _Spawner:
    """One long-lived thread that starts every bundle process.

    bwrap's ``--die-with-parent`` is ``PR_SET_PDEATHSIG``, which fires when
    the *thread* that forked the process exits, not the process. A reload
    runs on the thread that handled a registry notice and a crash restart on
    the acceptor's thread; both end within moments, and a process forked
    there was killed (SIGKILL) as soon as they did. Forking on this thread,
    which lives as long as the runtime, keeps ``--die-with-parent`` meaning
    "the runtime is gone".
    """

    def __init__(self) -> None:
        import queue

        self._jobs: "queue.Queue[Any]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def _run(self) -> None:
        while True:
            job, done = self._jobs.get()
            try:
                done["value"] = job()
            except BaseException as exc:  # handed back to the caller
                done["error"] = exc
            finally:
                done["event"].set()

    def call(self, job: Callable[[], Any]) -> Any:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name="bundle-process-spawner")
                self._thread.start()
        if threading.current_thread() is self._thread:
            return job()
        done: Dict[str, Any] = {"event": threading.Event()}
        self._jobs.put((job, done))
        done["event"].wait()
        if "error" in done:
            raise done["error"]
        return done["value"]


_SPAWNER = _Spawner()


def _popen(argv: List[str], env: Dict[str, str], *, log: Callable[[str], None]) -> Launched:
    process = _SPAWNER.call(lambda: subprocess.Popen(
        argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True, close_fds=True,
    ))
    return Launched(process, log=log)


def egress_env(sandbox_socket_dir: str) -> Dict[str, str]:
    """The environment that routes a sandboxed process's HTTP(S) through the runtime's egress proxy."""
    from motet.core.bundles.process.egress import EGRESS_SOCKET_NAME

    proxy = f"http://127.0.0.1:{EGRESS_PORT}"
    return {
        ENV_EGRESS_SOCKET: os.path.join(sandbox_socket_dir, EGRESS_SOCKET_NAME),
        ENV_EGRESS_PORT: str(EGRESS_PORT),
        "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
        "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
    }


def _clean_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The child's environment: nothing of the runtime's (no lease, no URLs, no keys)."""
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update({k: v for k, v in (extra or {}).items() if v is not None})
    return env


class PlainLauncher(Launcher):
    """A plain subprocess with a clean environment: tests and an operator's shell."""

    name = LAUNCHER_PLAIN

    def start(self, spec: LaunchSpec, *, log: Callable[[str], None]) -> Optional[Launched]:
        argv = spec.host_argv(socket_path=spec.socket_path, bundle_dir=spec.bundle_dir, packages=spec.packages)
        extra: Dict[str, str] = {"MOTET_WORKER_BUNDLE_ID": spec.bundle_id, **spec.host_env()}
        pythonpath = os.environ.get("MOTET_BUNDLE_PROCESS_PYTHONPATH") or os.environ.get("PYTHONPATH")
        if pythonpath:
            extra["PYTHONPATH"] = pythonpath
        return _popen(argv, _clean_env(extra), log=log)


class AttachLauncher(Launcher):
    """Docker: the bundle container's init runs the process; the runtime only listens."""

    name = LAUNCHER_ATTACH
    owns_process = False
    network_isolated = True

    def start(self, spec: LaunchSpec, *, log: Callable[[str], None]) -> Optional[Launched]:
        # The bundle container's init appends the process's output beside the socket.
        follow_output(os.path.join(os.path.dirname(spec.socket_path), OUTPUT_FILE_NAME), log=log,
                      bundle_id=spec.bundle_id)
        return None


def _limits_required() -> bool:
    """Whether the bwrap launcher refuses to start without its cgroup limits (on unless set to 0)."""
    return env_flag(ENV_LIMITS_REQUIRED, default=True)


def _userns_wanted() -> bool:
    return env_flag(ENV_USERNS, default=True)


def _ro_bind_if_present(argv: List[str], path: str, target: Optional[str] = None) -> None:
    if os.path.exists(path):
        argv += ["--ro-bind", path, target or path]


class BwrapLauncher(Launcher):
    """A Firecracker guest: bubblewrap around the platform's interpreter for the bundle's runtime, with the bundle's
    packages and tree bound in and the seat runtime's own prefix hidden."""

    name = LAUNCHER_BWRAP
    network_isolated = True

    def __init__(self, *, bwrap: str = "", userns: Optional[bool] = None) -> None:
        self.bwrap = bwrap or shutil.which("bwrap") or "bwrap"
        self.userns = _userns_wanted() if userns is None else userns
        self.limits: Dict[str, Any] = {}

    def argv(self, spec: LaunchSpec) -> List[str]:
        python = runtime_language(spec.runtime) != "node"
        interpreter = python_binary(spec.runtime) if python else spec.interpreter
        runtime_prefix = os.path.dirname(os.path.dirname(os.path.realpath(interpreter)))
        socket_dir = os.path.dirname(spec.socket_path)
        argv: List[str] = [self.bwrap]
        for path in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/ssl", "/etc/ca-certificates",
                     "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ld.so.cache",
                     "/etc/alternatives", "/etc/localtime"):
            _ro_bind_if_present(argv, path)
        # The seat runtime's own interpreter and packages (its SDK among them) are not the bundle's: an empty
        # tmpfs covers them where the binds above brought them in. /usr itself is the distribution's.
        own_prefix = os.path.realpath(sys.prefix)
        if own_prefix not in ("/usr", "/") and own_prefix != runtime_prefix and os.path.isdir(own_prefix) \
                and own_prefix.startswith(("/usr/", "/lib/", "/bin/", "/sbin/")):
            argv += ["--tmpfs", own_prefix]
        if not runtime_prefix.startswith("/usr"):
            _ro_bind_if_present(argv, runtime_prefix)
        if spec.packages and os.path.isdir(spec.packages):
            argv += ["--ro-bind", spec.packages, SANDBOX_PACKAGES]
        bundle_target = f"{SANDBOX_BUNDLE_ROOT}/{spec.bundle_id}"
        argv += ["--ro-bind", spec.bundle_dir, bundle_target]
        argv += ["--bind", socket_dir, SANDBOX_SOCKET_DIR]
        argv += ["--tmpfs", "/tmp", "--tmpfs", "/home", "--dev", "/dev", "--proc", "/proc"]
        # No network of its own: only loopback, where the SDK forwards HTTP(S) to the runtime's egress proxy.
        argv += ["--unshare-net", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--new-session", "--die-with-parent"]
        if self.userns:
            argv += ["--unshare-user", "--uid", str(NOBODY_UID), "--gid", str(NOBODY_UID), "--cap-drop", "ALL"]
        argv += ["--chdir", "/tmp", "--"]
        argv += spec.host_argv(
            socket_path=os.path.join(SANDBOX_SOCKET_DIR, os.path.basename(spec.socket_path)),
            bundle_dir=bundle_target,
            packages=SANDBOX_PACKAGES if spec.packages and os.path.isdir(spec.packages) else "",
            isolated=True,
        )
        return argv

    def _prepare_limits(self, log: Callable[[str], None]) -> Optional[str]:
        """Write the bundle cgroup's limits; its ``cgroup.procs`` path, or None when it cannot be used.

        The process is started inside the cgroup (``start``), so bwrap and
        everything it forks are limited from their first instruction.
        """
        memory_mib = env_int(ENV_MEMORY_MIB, DEFAULT_MEMORY_MIB)
        pids_max = env_int(ENV_PIDS_MAX, DEFAULT_PIDS_MAX)
        group = os.path.join(CGROUP_ROOT, CGROUP_NAME)
        report: Dict[str, Any] = {"memory_mib": memory_mib, "pids_max": pids_max, "cgroup": "unavailable"}
        procs: Optional[str] = None
        try:
            if not os.path.isdir(os.path.join(CGROUP_ROOT)) or not os.access(CGROUP_ROOT, os.W_OK):
                raise OSError("cgroup filesystem is not writable")
            os.makedirs(group, exist_ok=True)
            if memory_mib > 0:
                with open(os.path.join(group, "memory.max"), "w") as fh:
                    fh.write(str(memory_mib * 1024 * 1024))
            if pids_max > 0:
                with open(os.path.join(group, "pids.max"), "w") as fh:
                    fh.write(str(pids_max))
            procs = os.path.join(group, "cgroup.procs")
            report["cgroup"] = group
        except OSError as exc:
            report["cgroup_error"] = str(exc)
        self.limits = report
        log(f"BUNDLE_PROCESS_LIMITS {' '.join(f'{k}={v}' for k, v in report.items())}")
        return procs

    def start(self, spec: LaunchSpec, *, log: Callable[[str], None]) -> Optional[Launched]:
        procs = self._prepare_limits(log)
        if procs is None and _limits_required():
            raise RuntimeError(
                f"the bundle process's limits could not be applied ({self.limits.get('cgroup_error')}); "
                f"it does not start without them ({ENV_LIMITS_REQUIRED}=0 allows it)"
            )
        argv = self.argv(spec)
        if procs is not None:
            # The shell joins the cgroup, then becomes bwrap: nothing of the
            # bundle runs outside it, and a failed join starts nothing.
            argv = ["/bin/sh", "-c", 'echo $$ > "$1" && shift && exec "$@"', "motet-bundle-launch", procs, *argv]
        # Identity and the egress route, as the Docker pair passes them: bundle code sees the same on both backends.
        env = _clean_env({"HOME": "/tmp", "MOTET_WORKER_BUNDLE_ID": spec.bundle_id, **egress_env(SANDBOX_SOCKET_DIR),
                          **spec.host_env()})
        return _popen(argv, env, log=log)


def launcher_name(environ: Optional[Dict[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    name = (env.get(ENV_LAUNCHER) or "").strip().lower()
    return name if name in (LAUNCHER_BWRAP, LAUNCHER_ATTACH, LAUNCHER_PLAIN) else LAUNCHER_PLAIN


def launcher_for(environ: Optional[Dict[str, str]] = None) -> Launcher:
    name = launcher_name(environ)
    if name == LAUNCHER_BWRAP:
        return BwrapLauncher()
    if name == LAUNCHER_ATTACH:
        return AttachLauncher()
    return PlainLauncher()


def socket_dir(environ: Optional[Dict[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return (env.get(ENV_SOCKET_DIR) or DEFAULT_SOCKET_DIR).strip() or DEFAULT_SOCKET_DIR


__all__ = [
    "AttachLauncher",
    "BwrapLauncher",
    "DEFAULT_SOCKET_DIR",
    "ENV_LAUNCHER",
    "GUEST_SOCKET_DIR",
    "ENV_PACKAGES",
    "ENV_SOCKET_DIR",
    "LAUNCHER_ATTACH",
    "LAUNCHER_BWRAP",
    "LAUNCHER_PLAIN",
    "ENV_PYTHON",
    "LaunchSpec",
    "Launched",
    "Launcher",
    "PlainLauncher",
    "launcher_for",
    "launcher_name",
    "socket_dir",
]
