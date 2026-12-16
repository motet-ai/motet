"""
Motet SDK - ``python -m motet_sdk.process``: the bundle process entry point.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    Same as ``python -m motet_sdk.process.host``.
"""

from motet_sdk.process.host import main

if __name__ == "__main__":
    raise SystemExit(main())
