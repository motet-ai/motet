"""
Motet SDK - TypeScript bundle SDK spike: the session paths the local runtime does not drive

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-04

Description:
    A hand-driven runtime side of the bundle-process session (``motet_sdk.process.wire``
    frames, every message checked against ``interface_v1.json``) for the paths
    ``LocalRuntime`` never takes: a suspended ``compose.do`` (the body rethrows,
    and the body swallows it), the ``hook`` method, ``quiesce`` followed by the
    session closing and the process reconnecting with a fresh ``ready``, an
    oversized incoming frame (the process drops the session and reconnects),
    ``ping`` and ``reload`` (exit status 75). Runs the spike's Node host
    against the TypeScript fixture, or the Python host against the same steps
    with ``--python`` (hosted-demo has no suspend probe, so only the shared
    steps run there).

Dependencies:
    - motet_sdk.process.wire / interface: frames and the description every message is checked against
    - node on PATH, the spike's ``src/host.ts`` and ``fixture/hosted-demo-ts``

Usage:
    PYTHONPATH=motet-sdk/src python motet-sdk/typescript/spike/session_probe.py
    PYTHONPATH=motet-sdk/src python motet-sdk/typescript/spike/session_probe.py --python

Notes:
    - Prints one line per step and exits 1 when a step fails or a message breaks the description.
"""

from __future__ import annotations

import argparse
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from motet_sdk.process import wire
from motet_sdk.process.interface import interface, validate_params, validate_result

SPIKE = Path(__file__).resolve().parent
TS_FIXTURE = SPIKE / "fixture" / "hosted-demo-ts"
PY_FIXTURE = SPIKE.parents[2] / "tests" / "bundles" / "hosted-demo"
CONTEXT = {"task_id": "t1", "command_id": "c1", "conversation_id": "conv", "tenant_id": "local",
           "principal_id": "local-user", "project_id": "default", "bundle_id": ""}

problems: List[str] = []


def check(ok: bool, step: str, detail: Any = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'} {step}" + (f": {detail}" if detail != "" else ""), flush=True)
    if not ok:
        problems.append(step)


class Side:
    """The runtime's side of one session."""

    def __init__(self, conn: socket.socket) -> None:
        self.conn = conn
        self.next_id = 1000

    def read(self, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        self.conn.settimeout(timeout)
        message = wire.read_frame(self.conn)
        if message is None:
            return None
        if wire.is_request(message) or wire.is_notification(message):
            for p in validate_params(str(message["method"]), message.get("params")):
                problems.append(f"{message['method']}: {p}")
                print(f"VIOLATION {message['method']}: {p}")
        return message

    def accept_ready(self) -> Dict[str, Any]:
        ready = self.read()
        assert ready and ready.get("method") == "ready", ready
        spec = interface()
        self.conn.sendall(wire.encode_frame(wire.result_reply(ready["id"], {
            "accepted": True, "protocol_version": wire.PROTOCOL_VERSION, "interface_version": spec.version})))
        return ready["params"]

    def request(self, method: str, params: Dict[str, Any], *, serve: Optional[Any] = None, timeout: float = 10.0) -> Dict[str, Any]:
        self.next_id += 1
        rid = self.next_id
        self.conn.sendall(wire.encode_frame(wire.request(method, params, rid)))
        while True:
            message = self.read(timeout)
            assert message is not None, f"session closed waiting for {method}"
            if wire.is_reply(message) and message.get("id") == rid:
                if "result" in message:
                    for p in validate_result(method, message["result"]):
                        problems.append(f"{method} result: {p}")
                        print(f"VIOLATION {method} result: {p}")
                return message
            if wire.is_request(message) and serve is not None:
                serve(self, message)
            elif wire.is_notification(message):
                continue
            else:
                raise AssertionError(f"unexpected {message}")


def suspend_upcall(side: Side, message: Dict[str, Any]) -> None:
    """compose.do with suspend: answer Suspended, as a runtime does when the wait suspends."""
    params = message.get("params") or {}
    if message.get("method") == "compose.do" and params.get("suspend"):
        side.conn.sendall(wire.encode_frame(wire.error_reply(message["id"], wire.E_SUSPENDED, "the wait suspended")))
    else:
        side.conn.sendall(wire.encode_frame(wire.error_reply(message["id"], wire.E_PROTOCOL, "not served here")))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", action="store_true", help="run the Python host against hosted-demo")
    parser.add_argument("--node", default="node")
    args = parser.parse_args()
    tmp = tempfile.mkdtemp(prefix="tsp-", dir="/tmp")
    sock_path = os.path.join(tmp, "session.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(4)
    listener.settimeout(15)
    bundle = PY_FIXTURE if args.python else TS_FIXTURE
    host = ([sys.executable, "-m", "motet_sdk.process.host"] if args.python
            else [args.node, "--disable-warning=ExperimentalWarning", "--expose-gc", str(SPIKE / "src" / "host.ts")])
    proc = subprocess.Popen(host + ["serve", "--socket", sock_path, "--bundle", str(bundle), "--slots", "4"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env={**os.environ})
    try:
        conn, _ = listener.accept()
        side = Side(conn)
        ready = side.accept_ready()
        check(ready.get("language") == ("python" if args.python else "typescript"), "ready", ready.get("language"))
        check(ready["interface"].get("sha256") == interface().sha256, "ready carries the interface's sha256")
        described = side.request("describe", {})
        check("result" in described and bool(described["result"].get("commands")), "describe")

        pong = side.request("ping", {})
        check(pong.get("result") == {"pong": True}, "ping")

        hooks = side.request("hook", {"kind": "on_wake", "timeout_seconds": 2})
        check("result" in hooks and len(hooks["result"]["ran"]) == 1, "hook on_wake", hooks.get("result"))

        if not args.python:
            ns = described["result"]["namespace"]
            ctx = {**CONTEXT, "bundle_id": ns}
            for swallow in (False, True):
                reply = side.request("call", {"call": f"s{int(swallow)}", "kind": "command", "name": f"{ns}.suspend_probe",
                                              "data": {"swallow": swallow}, "context": ctx}, serve=suspend_upcall)
                check(wire.error_name(reply.get("error")) == wire.E_SUSPENDED,
                      f"suspended wait, body {'swallows' if swallow else 'rethrows'}: call answered Suspended",
                      reply.get("error", {}).get("message"))

        settled = side.request("quiesce", {})
        check(settled.get("result", {}).get("settled") is True, "quiesce", settled.get("result"))
        conn.close()  # the seat closes the session before the snapshot
        started = time.monotonic()
        conn, _ = listener.accept()
        side = Side(conn)
        again = side.accept_ready()
        check(again.get("pid") == ready.get("pid"), "reconnect after quiesce: same process, fresh ready",
              f"{(time.monotonic() - started) * 1000:.0f} ms")
        check(side.request("ping", {}).get("result") == {"pong": True}, "ping on the new session")

        # A frame header over the limit: the process drops the session and reconnects.
        conn.sendall(struct.pack(">II", wire.MAX_FRAME_BYTES, 16))
        closed = side.read(5.0) is None
        conn.close()
        conn, _ = listener.accept()
        side = Side(conn)
        side.accept_ready()
        check(closed, "an oversized incoming frame closes the session; the process reconnects")

        drained = side.request("reload", {"drain_seconds": 1})
        check(drained.get("result", {}).get("draining") is True, "reload", drained.get("result"))
        code = proc.wait(timeout=10)
        check(code == 75, "reload exit status", code)
    except Exception as exc:  # the probe's own failure: say what happened, then the host's stderr
        check(False, "probe", f"{type(exc).__name__}: {exc}")
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
        stderr = proc.stderr.read() if proc.stderr else ""
        listener.close()
        print("--- host stderr ---")
        print("\n".join(line for line in stderr.splitlines() if line.startswith("BUNDLE_PROCESS") or "Error" in line))
    print("OK" if not problems else f"FAILED: {problems}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
