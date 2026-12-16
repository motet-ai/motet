"""
Motet SDK - The device link: the contract between a device and its tenant's broker.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-17

Description:
    A person's device runs leaf calls for its tenant's device broker seat
    over a link: the bundle process wire's JSON-RPC frames inside a Noise IK
    session, held to the ``device_v1`` interface. Both ends import this
    package; the device runtime (``motet-device``) and the broker seat (the
    runtime) implement it. Needs the ``link`` extra (``cryptography``).

Dependencies:
    - motet_sdk.link.noise: Noise_IK_25519_ChaChaPoly_BLAKE2s
    - motet_sdk.link.session: encrypted frames over an asyncio stream
    - motet_sdk.link.peer: JSON-RPC on the link
    - motet_sdk.link.device: the device_v1 interface

Usage:
    from motet_sdk.link.session import initiate
    from motet_sdk.link.peer import LinkPeer, SIDE_DEVICE

Notes:
    - Import the submodules; this package imports nothing so the SDK loads
      without ``cryptography``.
"""
