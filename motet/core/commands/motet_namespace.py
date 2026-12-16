"""
Motet - Motet decorator namespace

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    The runtime's ``motet`` namespace: ``@motet.command`` for core
    commands. Bundle code imports ``motet`` from ``motet_sdk`` and runs in
    its bundle process; the runtime never imports it.

Dependencies:
    - .decorator: motet_command (command impl)

Usage:
    from motet import motet

    @motet.command(timeout_seconds=60)
    def my_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
        return {"ok": True}
"""

from __future__ import annotations

from typing import Any

# Attach the decorator implementations as namespace attributes.
from motet.core.commands import decorator as _decorator_mod


class _MotetNamespace:
    """
    Namespace object for the runtime's decorators (ADR-0089): ``@motet.command``.
    Attributes are set on the instance so they are not bound as methods when called.
    """

    command: Any


motet = _MotetNamespace()
motet.command = _decorator_mod.motet_command
