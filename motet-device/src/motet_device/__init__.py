"""
Motet - Device runtime package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    The process that runs on a person's machine and does device tools'
    leaf work for their tenant's device broker seat, over an end-to-end
    encrypted link (``motet_sdk.link``). It holds nothing of the tenant.

Dependencies:
    - motet_device.runtime: DeviceRuntime
    - motet_device.config: DeviceConfig, the device's own allowlists
    - motet_device.leaves: the tools' leaf work
    - motet_device.main: ``python -m motet_device --home <dir>``

Usage:
    python -m motet_device --home ~/.motet/devices/default   # what motet device start runs

Notes:
    - Started by ``motet``; not a Motet worker (no roster row, no stream).
"""
