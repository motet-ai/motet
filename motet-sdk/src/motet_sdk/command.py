"""
Motet SDK - Command context and identity helpers.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    get_motet_context and resolve_current_identity for bundle commands. In a
    bundle process (``motet_sdk.process.host``) the host binds each call's
    ``RemoteMotetContext`` here for the thread that runs it, so tools and helper
    functions reach the context without a parameter. Developing or testing
    locally, nothing is bound: get_motet_context returns None and
    resolve_current_identity returns the supplied defaults or raises. Commands
    are declared with @motet.command (motet_sdk.motet_namespace).
"""

from __future__ import annotations

import contextvars
from typing import TYPE_CHECKING, Any, Iterator, Optional
from contextlib import contextmanager

if TYPE_CHECKING:
    from motet_sdk.models import IdentityContext

_current_context: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar("motet_sdk_context", default=None)


@contextmanager
def bound_context(motet: Any) -> Iterator[None]:
    """Bind ``motet`` as the current context for the block (the bundle process host uses this per call)."""
    token = _current_context.set(motet)
    try:
        yield
    finally:
        _current_context.reset(token)


def get_motet_context() -> Optional[Any]:
    """
    Return the current MotetContext when a command or tool is running, else None.

    In a bundle process the host binds each call's context for the thread
    that runs it. In a unit test or a local script nothing is bound. Prefer
    passing motet as the second parameter to your command function instead
    of calling this.
    """
    return _current_context.get()


def resolve_current_identity(
    *,
    system_defaults: Optional["IdentityContext"] = None,
) -> "IdentityContext":
    """
    Resolve the current principal identity.

    Returns an ``IdentityContext`` (frozen dataclass with ``tenant_id``,
    ``project_id``, ``principal_id``) from the current MotetContext when a
    command or tool is running. Otherwise ``system_defaults`` is returned,
    and without one ValueError is raised. Use MockMotetContext for testing
    commands, or pass system_defaults for system-scoped tools.
    """
    from motet_sdk.models import IdentityContext

    motet = get_motet_context()
    if motet is not None:
        return IdentityContext(
            tenant_id=str(getattr(motet, "tenant_id", "") or ""),
            project_id=str(getattr(motet, "project_id", "") or ""),
            principal_id=str(getattr(motet, "principal_id", "") or ""),
        )
    if system_defaults is not None:
        return system_defaults
    raise ValueError(
        "resolve_current_identity: no runtime context available. "
        "In tests, pass system_defaults or use MockMotetContext."
    )
