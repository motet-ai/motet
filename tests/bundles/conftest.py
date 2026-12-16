"""
Motet - Test Bundle Collection Guard

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The bundles under tests/bundles/ are fixtures. A bundle's own tests (its
    ``tests/`` directory) run inside the bundle's image with
    ``motet bundle test tests/bundles/<name>``, where its packages (from
    its worker requirements) are installed; this suite's interpreter does not
    have them. ``collect_ignore_glob`` keeps a ``pytest tests/`` run from
    collecting them.

Dependencies:
    - pytest: collection hook (collect_ignore_glob)

Usage:
    Automatic. Run a fixture bundle's own tests with:

        motet bundle test tests/bundles/local-probe

Notes:
    - The fixtures themselves are exercised by tests/unit (bundle loading,
      describe, LocalRuntime, check).
"""

collect_ignore_glob = ["*/tests/*.py"]
