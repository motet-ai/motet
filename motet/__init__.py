"""
Motet - Main Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    Root package of the Motet runtime. Exports the ``motet`` namespace
    (``@motet.command`` for core commands; bundle code uses the SDK's) and
    the product version.

Dependencies:
    - motet.core.commands.motet_namespace: the ``motet`` decorator namespace
    - motet._version: product version from package metadata
    - motet.log_safety: no traceback locals, credentials in URLs redacted

Usage:
    from motet import motet

    @motet.command()
    def my_command(data: MyData, motet: MotetContext) -> dict: ...

Notes:
    - ``motet`` loads on first access, so ``import motet`` stays light on
      the worker boot path.
    - Importing the package runs ``motet.log_safety.install()`` first, so no
      process that runs Motet code logs a traceback's locals or a URL's
      password, whatever logging setup it chooses later.
    - ``__version__`` is the product version from package metadata
      (root pyproject.toml), not a per-file or FSL-conversion date.
    - Every other name is imported from the module that defines it
      (``motet.core.stack.MotetStack``, ``motet.core.types.Message``, ...).
"""

from typing import Any
import importlib

from . import log_safety as _log_safety

_log_safety.install()

from ._version import get_version  # noqa: E402

__version__ = get_version()

__all__ = ["motet"]


def __getattr__(name: str) -> Any:
    if name == "motet":
        return importlib.import_module("motet.core.commands.motet_namespace").motet
    raise AttributeError(f"module 'motet' has no attribute '{name}'")
