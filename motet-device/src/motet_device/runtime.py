"""
Motet - Device runtime: the process on a person's machine that runs leaf calls for its tenant

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``DeviceRuntime`` dials out (``connect``), runs the Noise IK handshake
    with its tenant's device broker as the initiator, says ``ready``, and
    then serves the broker: ``describe`` (what it offers now), ``call`` (one
    leaf, under its own allowlists and a deadline), ``cancel``, ``notify``
    (a desktop notification for the person) and ``ping``.
    It holds nothing of the tenant: no Valkey access, no vault access, no
    tenant key, no user grant. A call tells it only the tool, the leaf's
    arguments, the deadline and who it is for.

    It takes at most ``max_calls`` calls at once and answers ``Busy`` past
    that. A command killed at its deadline answers with ``timed_out``; any
    other call still running a second past its deadline answers
    ``Timeout``; a ``cancel`` stops the call (a running command is killed)
    and answers ``Cancelled``.
    ``run_forever`` reconnects with backoff after the link drops, as after a
    laptop sleeps. ``stop`` ends it at once and closes the relay connection
    (``disconnect``).

Dependencies:
    - motet_sdk.link: the session, the peer and the device_v1 interface
    - motet_device.leaves: the work of each tool
    - motet_device.config: the allowlists
    - motet_device.sandbox: whether a sandboxed command starts, for ``describe``
    - motet_device.notices: the desktop notification ``notify`` shows

Usage:
    client = RelayDeviceClient(open_relay, token=token, device_id="dev_1")
    runtime = DeviceRuntime(config=config, keys=keys, device_id="dev_1", broker_public=pub,
                            connect=client.attached, disconnect=client.close)
    await runtime.run_forever()

Notes:
    - ``connect`` returns ``(reader, writer)`` already past the relay's own
      authentication; the handshake and everything after are end to end
      with the broker.
    - What the device offers is read from its config at start; ``describe``
      answers it for each link. A changed config applies when the runtime
      restarts. ``describe``'s ``warnings`` say when commands run without a
      sandbox (``exec_unsandboxed``) or are refused because none starts;
      its ``shell`` says whether commands run sandboxed, whether an
      approved command may run outside the sandbox and the device's own
      deny list, so the platform asks and refuses as the device would.
    - ``RUNTIME_VERSION`` is the installed ``motet-device`` package's
      version, or ``source`` when the runtime runs from a checkout that is
      not installed.
    - ``READY_TIMEOUT_SECONDS`` (the SDK's, as on the broker) bounds the
      handshake and ``ready``.
    - ``on_state`` hears the link's changes: ``linked`` at ``ready``,
      ``ended`` when a link that got that far closes, and ``failed`` or
      ``refused`` with the error when one does not open. The entry point
      writes them to the device home for ``motet device status``.
    - ``ready`` says the device interface version this runtime speaks
      (``INTERFACE_VERSION``). A broker that serves another one refuses the
      link with the cause, which the runtime logs at error
      (``device_link_refused``) and retries every ``BACKOFF_MAX_SECONDS``:
      the person updates ``motet-device``.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import platform
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import structlog

from motet_device import sandbox
from motet_device.config import DeviceConfig, Refused
from motet_device.leaves import LeafFailed, offered, run_leaf
from motet_device.notices import notify_person
from motet_sdk.link import noise
from motet_sdk.link.device import (
    E_BUSY,
    E_CALL_FAILED,
    E_CANCELLED,
    E_NOT_FOUND,
    E_PROTOCOL,
    E_REFUSED,
    E_TIMEOUT,
    INTERFACE_VERSION,
    PROTOCOL_NAME,
    PROTOCOL_VERSION,
    READY_TIMEOUT_SECONDS,
    device_interface,
    validate_args,
    validate_leaf_result,
)
from motet_sdk.link.device_home import NETWORK_LOCAL_WARNING, UNSANDBOXED_WARNING
from motet_sdk.link.peer import SIDE_DEVICE, LinkError, LinkPeer
from motet_sdk.link.session import ByteWriter, SecureLink, initiate

logger = structlog.get_logger(__name__)

RUNTIME_NAME = "motet-device"
# A leaf that honours its deadline (a command it kills) answers first; past this grace the runtime does.
DEADLINE_GRACE_SECONDS = 1.0
BACKOFF_MIN_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 60.0

Connect = Callable[[], Awaitable[Tuple[asyncio.StreamReader, ByteWriter]]]
# What ``on_state`` hears, with the error for the last two.
STATE_LINKED = "linked"
STATE_ENDED = "ended"
STATE_FAILED = "failed"
STATE_REFUSED = "refused"


def _runtime_version() -> str:
    """The installed motet-device's version; ``source`` when it runs from a checkout without being installed."""
    try:
        return importlib.metadata.version(RUNTIME_NAME)
    except importlib.metadata.PackageNotFoundError:
        return "source"


RUNTIME_VERSION = _runtime_version()


class DeviceRuntime:
    """One device's runtime: a link to its broker and the calls running on it."""

    def __init__(self, *, config: DeviceConfig, keys: noise.KeyPair, device_id: str, broker_public: bytes,
                 connect: Connect, disconnect: Optional[Callable[[], None]] = None,
                 on_state: Optional[Callable[[str, Optional[str]], None]] = None) -> None:
        """``connect`` opens a link's byte stream; ``disconnect`` closes what it holds open (the relay connection);
        ``on_state`` hears each change of the link (a state and, for a link that did not open, the error)."""
        self.config = config
        self._keys = keys
        self.device_id = device_id
        self._broker_public = broker_public
        self._connect = connect
        self._disconnect = disconnect
        self._on_state = on_state
        self._calls: Dict[str, asyncio.Task] = {}
        self._stopping = False
        self._forever: Optional[asyncio.Task] = None
        self.peer: Optional[LinkPeer] = None

    # --- the link ---

    def _say(self, state: str, error: Optional[str] = None) -> None:
        if self._on_state is not None:
            self._on_state(state, error)

    async def run_once(self, *, on_ready: Optional[Callable[[], None]] = None) -> bool:
        """Connect, handshake, say ready, and serve until the link closes; True when it got as far as ready."""
        reader, writer = await self._connect()
        link: SecureLink = await asyncio.wait_for(
            initiate(reader, writer, keys=self._keys, broker_public=self._broker_public, device_id=self.device_id),
            READY_TIMEOUT_SECONDS,
        )
        peer = LinkPeer(
            link, side=SIDE_DEVICE,
            handlers={"describe": self._describe, "call": self._call, "ping": self._ping},
            notifications={"cancel": self._cancel, "notify": self._notify},
        )
        self.peer = peer
        serving = asyncio.ensure_future(peer.run())
        ready = False
        try:
            await peer.request("ready", {
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "interface": {"version": INTERFACE_VERSION, "sha256": device_interface().sha256},
                "runtime": {"name": RUNTIME_NAME, "version": RUNTIME_VERSION},
                "device_id": self.device_id,
                "platform": {"os": platform.system().lower(), "arch": platform.machine().lower()},
            }, timeout=READY_TIMEOUT_SECONDS)
            logger.info("device_link_ready", device_id=self.device_id)
            ready = True
            self._say(STATE_LINKED)
            if on_ready is not None:
                on_ready()
            await serving
            return ready
        finally:
            serving.cancel()
            for task in list(self._calls.values()):
                task.cancel()
            await link.close()
            self.peer = None

    async def run_forever(self) -> None:
        """``run_once`` again after the link drops, backing off while it cannot connect; returns once stopped."""
        self._forever = asyncio.current_task()
        try:
            await self._run_forever()
        except asyncio.CancelledError:
            if not self._stopping:
                raise
        finally:
            self._forever = None

    async def _run_forever(self) -> None:
        backoff = BACKOFF_MIN_SECONDS
        while not self._stopping:
            ready = False
            try:
                ready = await self.run_once()
            except (OSError, asyncio.TimeoutError, ConnectionError, LinkError, noise.NoiseError) as exc:
                if isinstance(exc, LinkError) and exc.name == E_PROTOCOL:
                    # The broker refused this runtime (its version): only an update fixes it, so retry seldom.
                    logger.error("device_link_refused", device_id=self.device_id, error=str(exc))
                    backoff = BACKOFF_MAX_SECONDS
                    self._say(STATE_REFUSED, str(exc))
                else:
                    logger.warning("device_link_failed", device_id=self.device_id, error=str(exc),
                                   error_type=type(exc).__name__)
                    self._say(STATE_FAILED, str(exc) or type(exc).__name__)
            if self._stopping:
                break
            if ready:
                # The link worked and ended (the broker parked): wait for the next one at once.
                backoff = BACKOFF_MIN_SECONDS
                self._say(STATE_ENDED)
                continue
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX_SECONDS)

    def stop(self) -> None:
        """Stop now: the open link (or the wait for one) ends, the relay connection closes and ``run_forever`` returns."""
        self._stopping = True
        if self._forever is not None:
            self._forever.cancel()
        if self._disconnect is not None:
            self._disconnect()

    # --- requests from the broker ---

    async def _describe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"tools": offered(self.config), "folders": self.config.shared_folders(),
                "max_calls": self.config.max_calls, "runtime_version": RUNTIME_VERSION,
                "shell": self.config.shell_facts(), "warnings": await self._warnings()}

    async def _warnings(self) -> List[str]:
        """That commands run without a sandbox, why they are refused (no sandbox here, or it does not start), or that
        they may reach local addresses (``exec_network_local``)."""
        if not self.config.exec:
            return []
        if self.config.exec_unsandboxed:
            return [UNSANDBOXED_WARNING]
        refused = await sandbox.problem(self.config)
        if refused:
            return [refused]
        return [NETWORK_LOCAL_WARNING] if self.config.exec_network_local and self.config.exec_network_hosts else []

    async def _ping(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"pong": True}

    async def _call(self, params: Dict[str, Any]) -> Dict[str, Any]:
        call_id, tool = params["call"], params["tool"]
        if call_id in self._calls:
            raise LinkError(E_PROTOCOL, f"call {call_id!r} is already running")
        if len(self._calls) >= self.config.max_calls:
            raise LinkError(E_BUSY, f"this device already runs {self.config.max_calls} call(s)")
        if tool not in offered(self.config):
            raise LinkError(E_REFUSED, f"this device does not offer {tool!r} now")
        problems = validate_args(tool, params.get("args") or {})
        if problems:
            raise LinkError(E_PROTOCOL, f"{tool} arguments do not conform: {problems}")
        deadline = params.get("deadline_seconds")
        task = asyncio.ensure_future(run_leaf(tool, params.get("args") or {}, self.config, deadline))
        self._calls[call_id] = task
        logger.info("device_call_started", device_id=self.device_id, call=call_id, tool=tool,
                    principal_id=params["principal_id"])
        try:
            limit = deadline + DEADLINE_GRACE_SECONDS if deadline is not None else None
            result = await (asyncio.wait_for(task, limit) if limit is not None else task)
        except asyncio.TimeoutError:
            raise LinkError(E_TIMEOUT, f"{tool} ran past its deadline of {deadline} s") from None
        except asyncio.CancelledError:
            if task.cancelled():
                raise LinkError(E_CANCELLED, f"call {call_id!r} was cancelled") from None
            raise
        except Refused as exc:
            raise LinkError(E_REFUSED, str(exc)) from None
        except FileNotFoundError as exc:
            raise LinkError(E_NOT_FOUND, str(exc)) from None
        except LeafFailed as exc:
            raise LinkError(E_CALL_FAILED, str(exc)) from None
        finally:
            self._calls.pop(call_id, None)
        problems = validate_leaf_result(tool, result)
        if problems:
            raise LinkError(E_CALL_FAILED, f"{tool} produced a result that does not conform: {problems}")
        return result

    async def _notify(self, params: Dict[str, Any]) -> None:
        await notify_person(str(params["title"]), str(params.get("body") or ""))

    async def _cancel(self, params: Dict[str, Any]) -> None:
        task = self._calls.get(params["call"])
        if task is not None:
            logger.info("device_call_cancelled", device_id=self.device_id, call=params["call"],
                        reason=params.get("reason"))
            task.cancel()


__all__ = ["DeviceRuntime", "RUNTIME_NAME", "RUNTIME_VERSION"]
