"""
Motet - Device runtime: ``python -m motet_device --home <dir>``

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Runs ``motet_device.main.main``.

Dependencies:
    - motet_device.main: the entry point

Usage:
    python -m motet_device --home ~/.motet/devices/default

Notes:
    - ``motet device start`` runs this in the background.
"""

import sys

from motet_device.main import main

sys.exit(main())
