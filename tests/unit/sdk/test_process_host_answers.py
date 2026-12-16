"""
Motet - Bundle process host tests: what a cancelled or suspended call is answered with

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    Runs the real bundle process host (``python -m motet_sdk.process.host
    serve``) on a small bundle and plays the runtime's side of the session
    socket by hand, frame by frame. A call the runtime cancels gets no reply,
    whether its body returns afterwards or its next upcall raises
    ``CallCancelled``. A call whose upcall was answered ``Suspended`` is
    answered ``Suspended`` even when the body catches that error and returns.
    Every frame the host sends is checked against ``interface_v1.json``.

Dependencies:
    - motet_sdk.process.wire: frames both ways
    - motet_sdk.process.interface: the description each message is checked against
    - a ``python`` subprocess running the host from this tree's ``motet-sdk/src``

Usage:
    pytest tests/unit/sdk/test_process_host_answers.py -q

Notes:
    - No Docker, Valkey or runtime: the test is the runtime, over a Unix socket in a temp directory.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

from motet_sdk.process import wire
from motet_sdk.process.interface import validate_params, validate_result

SDK_SRC = Path(__file__).resolve().parents[3] / "motet-sdk" / "src"
CONTEXT = {"task_id": "t1", "command_id": "c1", "conversation_id": "conv", "tenant_id": "local",
           "principal_id": "local-user", "project_id": "default", "bundle_id": "answers"}

MANIFEST = """\
format_version: "1"
type: tools
namespace: answers
name: answers
version: "1.0.0"
description: "What the host answers cancelled and suspended calls with."
"""

COMMANDS = '''\
"""Commands the host answer tests drive."""
from __future__ import annotations

import time
from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class Wait(BaseCommandData):
    """How long to wait, and whether to upcall after."""

    seconds: float = Field(default=0.5)
    upcall_after: bool = Field(default=False)


class Nothing(BaseCommandData):
    """No input."""


@motet.command(timeout_seconds=10)
def wait(data: Wait, motet: MotetContext) -> Dict[str, Any]:
    """Sleep, then return or read state."""
    time.sleep(data.seconds)
    if data.upcall_after:
        motet.state.get("k")
    return {"waited": data.seconds}


@motet.command(timeout_seconds=10, resumable=True)
def swallow(data: Nothing, motet: MotetContext) -> Dict[str, Any]:
    """Suspend on a child and catch the suspension."""
    try:
        motet.do("core.echo", data={"x": 1}, suspend=True)
    except BaseException:  # noqa: B036 - the case under test
        return {"swallowed": True}
    return {"swallowed": False}
'''


class _Runtime:
    """The runtime's end of one session: listen, accept the host, answer ready, then frames by hand."""

    def __init__(self, bundle: Path, directory: str) -> None:
        self.path = os.path.join(directory, "session.sock")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(1)
        self.listener.settimeout(30)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(SDK_SRC), os.environ.get("PYTHONPATH", "")]))
        self.process = subprocess.Popen(
            [sys.executable, "-m", "motet_sdk.process.host", "serve", "--socket", self.path,
             "--bundle", str(bundle), "--bundle-id", "answers", "--slots", "4"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.sock, _ = self.listener.accept()
        self.problems: List[str] = []
        ready = self.read()
        assert ready is not None and ready["method"] == "ready", ready
        self.send(wire.result_reply(ready["id"], {"accepted": True, "protocol_version": wire.PROTOCOL_VERSION}))
        self._next = 100

    def send(self, message: Dict[str, Any]) -> None:
        self.sock.sendall(wire.encode_frame(message))

    def read(self, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        self.sock.settimeout(timeout)
        try:
            message = wire.read_frame(self.sock)
        except socket.timeout:
            return None
        if message is not None and "method" in message:
            self.problems += validate_params(str(message["method"]), message.get("params") or {})
        return message

    def call(self, name: str, data: Dict[str, Any], call_id: str) -> int:
        self._next += 1
        self.send(wire.request("call", {"call": call_id, "kind": "command", "name": name, "data": data,
                                        "context": CONTEXT, "deadline_seconds": 10}, self._next))
        return self._next

    def close(self) -> None:
        for closer in (self.sock.close, self.listener.close):
            try:
                closer()
            except OSError:
                pass
        self.process.terminate()
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.kill()


@pytest.fixture()
def runtime() -> Iterator[_Runtime]:
    with tempfile.TemporaryDirectory(prefix="mh-") as directory:  # short: a Unix socket path is capped
        bundle = Path(directory) / "answers"
        (bundle / "commands").mkdir(parents=True)
        (bundle / "manifest.yaml").write_text(MANIFEST)
        (bundle / "commands" / "answers.py").write_text(COMMANDS)
        side = _Runtime(bundle, directory)
        try:
            yield side
        finally:
            side.close()


def test_a_cancelled_call_whose_body_returns_later_gets_no_reply(runtime: _Runtime) -> None:
    runtime.call("answers.wait", {"seconds": 0.5}, "c-return")
    runtime.send(wire.notification("cancel", {"call": "c-return", "reason": "deadline"}))
    assert runtime.read(timeout=1.5) is None  # the body returned at 0.5 s; nothing was sent

    request_id = runtime.call("answers.wait", {"seconds": 0}, "c-next")  # the process still serves
    reply = runtime.read()
    assert reply is not None and reply["id"] == request_id and reply["result"]["data"] == {"waited": 0}
    assert runtime.problems == []


def test_a_cancelled_call_whose_next_upcall_raises_cancelled_gets_no_reply(runtime: _Runtime) -> None:
    runtime.call("answers.wait", {"seconds": 0.3, "upcall_after": True}, "c-upcall")
    runtime.send(wire.notification("cancel", {"call": "c-upcall", "reason": "caller"}))
    assert runtime.read(timeout=1.5) is None  # no state.get went out and no reply either
    assert runtime.problems == []


def test_an_uncancelled_call_still_gets_its_reply(runtime: _Runtime) -> None:
    request_id = runtime.call("answers.wait", {"seconds": 0.1}, "c-plain")
    reply = runtime.read()
    assert reply is not None and reply["id"] == request_id
    assert validate_result("call", reply["result"]) == [] and reply["result"]["data"] == {"waited": 0.1}


def test_a_body_that_catches_its_suspension_is_still_answered_suspended(runtime: _Runtime) -> None:
    request_id = runtime.call("answers.swallow", {}, "c-suspend")
    upcall = runtime.read()
    assert upcall is not None and upcall["method"] == "compose.do" and upcall["params"]["suspend"] is True
    runtime.send(wire.error_reply(upcall["id"], wire.E_SUSPENDED, "the child is running; the slice ends"))
    reply = runtime.read()
    assert reply is not None and reply["id"] == request_id
    assert "error" in reply and wire.error_name(reply["error"]) == wire.E_SUSPENDED
    assert runtime.problems == []
