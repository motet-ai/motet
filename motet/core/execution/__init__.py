"""
Motet - Workspace execution package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    Stable internal API for argv-style execution. Every command runs in a
    workspace through ``run_in_workspace`` (``workspace_exec``):
    core.code_shell and core.skill_shell resolve a workspace and pass an
    argv. No command runs on the worker itself.

    Import from the submodules: ``workspace_exec`` (the route),
    ``workspace_seat_client`` (the seat link), ``models``, ``image_stacks``
    and ``output_artifacts``.
"""
