"""
Motet - Preview relay: a workspace's previews on their own origins

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The preview relay (``server``): workspaces dial it per open preview,
    browsers reach those previews through it at ``p-<id>.<preview
    domain>``, and its own pages (``pages``) say when a preview ended,
    sleeps or does not answer. ``python -m motet.core.preview_relay`` runs
    it.

Dependencies:
    - .server: PreviewRelay, PreviewRelayConfig

Usage:
    from motet.core.preview_relay import PreviewRelay, PreviewRelayConfig

Notes:
    - It holds Valkey and nothing else: no database, vault or provider credential.
"""

from .server import PreviewRelay, PreviewRelayConfig

__all__ = ["PreviewRelay", "PreviewRelayConfig"]
