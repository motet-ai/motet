"""
Motet - Core Module

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Core package of the Motet runtime: commands, orchestration, workers,
    distributed state, tools, memory, models and the rest of the business
    logic that runs in the HTTP app and the Taskiq workers.

Dependencies:
    - None at package level; each subpackage declares its own

Usage:
    from motet.core.config import Config
    from motet.core.stack import MotetStack
    from motet.core.types import Message

Notes:
    - The package exports nothing itself; import from the module that
      defines a name, so importing ``motet.core`` loads no submodule.
"""
