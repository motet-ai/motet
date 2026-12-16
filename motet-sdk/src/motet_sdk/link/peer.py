"""
Motet SDK - A JSON-RPC peer on a device link, held to the device_v1 interface.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``LinkPeer`` runs one end of a ``SecureLink``: it numbers its own
    requests and matches replies, runs each incoming request in its own
    task, and hands notifications to their handlers. Every message is held
    to ``device_v1.json``: a method this end may not receive, params or a
    result that do not conform, are refused as ``motet.device.Protocol``.

    A handler answers by returning the result or raising ``LinkError`` with
    one of the interface's named errors; any other exception is answered as
    ``CallFailed`` with its message.

Dependencies:
    - motet_sdk.link.session: the encrypted frames
    - motet_sdk.link.device: the interface, named errors and codes
    - motet_sdk.process.wire: JSON-RPC message builders
    - motet_sdk.process.interface: params and result validation

Usage:
    peer = LinkPeer(link, side=SIDE_DEVICE, handlers={"call": on_call, "describe": on_describe},
                    notifications={"cancel": on_cancel})
    runner = asyncio.create_task(peer.run())
    await peer.request("ready", {...})

Notes:
    - ``run`` returns when the link closes; pending requests then fail with
      ``LinkClosed``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, Optional

from motet_sdk.link.device import (
    DIRECTION_TO_BROKER,
    DIRECTION_TO_DEVICE,
    E_CALL_FAILED,
    E_PROTOCOL,
    device_interface,
    error_code,
    error_names_by_code,
)
from motet_sdk.link.session import LinkClosed, SecureLink
from motet_sdk.process import wire
from motet_sdk.process.interface import KIND_NOTIFICATION, KIND_REQUEST, validate_params, validate_result

SIDE_DEVICE = "device"
SIDE_BROKER = "broker"

Handler = Callable[[Dict[str, Any]], Awaitable[Any]]
NotificationHandler = Callable[[Dict[str, Any]], Awaitable[None]]


class LinkError(Exception):
    """A named error of the device interface, raised by a handler or received in a reply."""

    def __init__(self, name: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.name = name
        self.message = message
        self.details = details or {}


class LinkPeer:
    """One end of a device link."""

    def __init__(self, link: SecureLink, *, side: str, handlers: Optional[Dict[str, Handler]] = None,
                 notifications: Optional[Dict[str, NotificationHandler]] = None) -> None:
        if side not in (SIDE_DEVICE, SIDE_BROKER):
            raise ValueError(f"unknown side {side!r}")
        self.link = link
        self.side = side
        self._handlers = dict(handlers or {})
        self._notifications = dict(notifications or {})
        self._spec = device_interface()
        self._incoming = DIRECTION_TO_DEVICE if side == SIDE_DEVICE else DIRECTION_TO_BROKER
        self._outgoing = DIRECTION_TO_BROKER if side == SIDE_DEVICE else DIRECTION_TO_DEVICE
        self._next_id = 0
        self._pending: Dict[int, asyncio.Future] = {}
        self._tasks: set = set()
        self._closed = False

    # --- sending ---

    def _entry(self, method: str, kind: str, direction: str) -> Dict[str, Any]:
        entry = self._spec.methods.get(method)
        if entry is None or entry["kind"] != kind or entry["direction"] != direction:
            raise ValueError(f"{method!r} is not a {kind} this end sends ({direction})")
        return entry

    async def request(self, method: str, params: Dict[str, Any], *, timeout: Optional[float] = None) -> Any:
        """Send a request and return its result; a named error raises ``LinkError``."""
        self._entry(method, KIND_REQUEST, self._outgoing)
        problems = validate_params(method, params, spec=self._spec)
        if problems:
            raise ValueError(f"{method} params do not conform: {problems}")
        if self._closed:
            raise LinkClosed("the link is closed")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self.link.send(wire.request(method, params, request_id))
            result = await asyncio.wait_for(future, timeout) if timeout else await future
        finally:
            self._pending.pop(request_id, None)
        problems = validate_result(method, result, spec=self._spec)
        if problems:
            raise LinkError(E_PROTOCOL, f"{method} result does not conform: {problems}")
        return result

    async def notify(self, method: str, params: Dict[str, Any]) -> None:
        self._entry(method, KIND_NOTIFICATION, self._outgoing)
        problems = validate_params(method, params, spec=self._spec)
        if problems:
            raise ValueError(f"{method} params do not conform: {problems}")
        await self.link.send(wire.notification(method, params))

    # --- receiving ---

    async def run(self) -> None:
        """Read until the link closes."""
        try:
            while True:
                message = await self.link.receive()
                if message is None:
                    break
                if wire.is_reply(message):
                    self._on_reply(message)
                elif wire.is_request(message):
                    self._spawn(self._on_request(message))
                elif wire.is_notification(message):
                    self._spawn(self._on_notification(message))
        finally:
            self._closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(LinkClosed("the link closed before the reply"))
            for task in list(self._tasks):
                task.cancel()

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_reply(self, message: Dict[str, Any]) -> None:
        future = self._pending.get(message.get("id"))  # type: ignore[arg-type]
        if future is None or future.done():
            return
        if "error" in message:
            error = message["error"] if isinstance(message["error"], dict) else {}
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            name = data.get("name") or error_names_by_code().get(error.get("code"), E_PROTOCOL)
            future.set_exception(LinkError(str(name), str(error.get("message") or name), data.get("details")))
        else:
            future.set_result(message.get("result"))

    async def _reply_error(self, request_id: Any, name: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        await self.link.send(wire.error_reply(request_id, name, message, details=details, code=error_code(name)))

    async def _on_request(self, message: Dict[str, Any]) -> None:
        request_id, method = message.get("id"), str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        entry = self._spec.methods.get(method)
        handler = self._handlers.get(method)
        if entry is None or entry["kind"] != KIND_REQUEST or entry["direction"] != self._incoming or handler is None:
            await self._reply_error(request_id, E_PROTOCOL, f"{method!r} is not a request this end serves")
            return
        problems = validate_params(method, params, spec=self._spec)
        if problems:
            await self._reply_error(request_id, E_PROTOCOL, f"{method} params do not conform: {problems}")
            return
        try:
            result = await handler(params)
        except LinkError as exc:
            await self._reply_error(request_id, exc.name, exc.message, exc.details)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the handler's own failure, answered with its message
            await self._reply_error(request_id, E_CALL_FAILED, f"{type(exc).__name__}: {exc}")
            return
        problems = validate_result(method, result, spec=self._spec)
        if problems:
            await self._reply_error(request_id, E_PROTOCOL, f"{method} result does not conform: {problems}")
            return
        await self.link.send(wire.result_reply(request_id, result))

    async def _on_notification(self, message: Dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        entry = self._spec.methods.get(method)
        handler = self._notifications.get(method)
        if entry is None or entry["kind"] != KIND_NOTIFICATION or entry["direction"] != self._incoming or handler is None:
            return
        if validate_params(method, params, spec=self._spec):
            return
        await handler(params)


__all__ = ["LinkError", "LinkPeer", "SIDE_BROKER", "SIDE_DEVICE"]
