"""
Motet - CLI Module Entry Point

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Runs ``motet`` as ``python -m motet_sdk.cli``, for environments where
    the console script is not on ``PATH`` (a container shell, a fresh venv).

Dependencies:
    - motet_sdk.cli: the root click group

Usage:
    python -m motet_sdk.cli --help
    python -m motet_sdk.cli workers readiness

Notes:
    - Same group and options as the ``motet`` console script.
"""

from motet_sdk.cli import main

if __name__ == "__main__":
    main()
