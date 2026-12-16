"""
Motet - Previews: a workspace's managed process shown to the conversation's owner

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The preview records, tokens and sessions (``store``). The tool
    ``core.code_preview`` opens and closes previews, the previews API lists
    them for the person and mints their one-time links, and the preview
    relay (``motet.core.preview_relay``) serves them.

Dependencies:
    - .store: PreviewStore, PreviewRecord, the relay's announcement

Usage:
    from motet.core.previews import PreviewStore
    PreviewStore().for_conversation("acme", "conv-1")

Notes:
    - Records live under the tenant (``{T}:previews:*``); sessions under
      ``motet:preview_session:*``, which no seat reaches.
"""

from .store import ENDED_REASONS, PreviewRecord, PreviewRefused, PreviewStore, RelaySettings, preview_url

__all__ = ["ENDED_REASONS", "PreviewRecord", "PreviewRefused", "PreviewStore", "RelaySettings", "preview_url"]
