"""
Motet - Tool search evaluation package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    The evaluation of ``core.tools_search``: a fixed catalog (the shipped
    builtins, evaluation MCP tools and agent skills) and intent queries
    measured as recall at 5 and MRR, hybrid and vector-only, plus skill
    recall in the skill group, against a committed baseline; and the skill
    catalog run that sets ``MOTET_SKILL_CATALOG_MAX_LISTED``.

Dependencies:
    - tests.evaluation.tools_search.layer1, catalog, skills, skill_catalog

Usage:
    python -m tests.evaluation.tools_search.layer1
    python -m tests.evaluation.tools_search.skill_catalog --collect

Notes:
    - See README.md in this folder.
"""
