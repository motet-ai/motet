"""
Motet - Devices package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    The tenant's device broker seat: it holds every link to the tenant's
    people's devices, through the device relay, and runs device tool calls
    on them.

Dependencies:
    - motet.core.devices.links: the links, device selection and calls

Usage:
    from motet.core.devices.links import DeviceLinks

Notes:
    - The device side is the ``motet-device`` package; the wire is
      ``motet_sdk.link``.
"""
