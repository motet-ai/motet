"""
Motet SDK - CLI Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The full ``motet``: bundle authoring, local stack, deploy, chat,
    commands, workers, vault and the other groups. It never imports the Motet
    runtime, so ``pip install "motet-sdk[cli]"`` alone runs every command.

Dependencies:
    - click: CLI framework
    - motet_sdk.cli.main: the root group with every command group registered

Usage:
    motet --help
    python -m motet_sdk.cli --help

    from motet_sdk.cli import main_group

Notes:
    - ``main`` is the console-script entry (``motet_sdk.cli:main``); it is the
      root click group itself.
"""

from .main import main_group

# Entry point: main is the click group to invoke
main = main_group

__all__ = [
    "main",
    "main_group",
]
