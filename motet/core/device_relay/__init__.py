"""
Motet - Device relay package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    The public door between people's devices and their tenant's device
    broker seat: a host process beside the Valkey gateway that splices
    their encrypted links and reads none of them.

Dependencies:
    - motet.core.device_relay.server: the relay
    - motet.core.device_relay.identity: device and broker authentication, records

Usage:
    python -m motet.core.device_relay

Notes:
    - The protocol is ``motet_sdk.link.relay``.
"""
