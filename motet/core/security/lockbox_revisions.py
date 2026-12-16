"""
Motet - The Lockbox: an entry's revision, for whoever holds a copy of its value

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An MCP server that acts as a person is started with that person's
    entry in its environment, and keeps it for as long as it runs. An
    entry's revision is how such a holder learns that its copy is no
    longer the entry: a random id minted each time the entry's secret is
    written (a token saved, a sign-in made or refreshed), never derived
    from the value.

    The revision is stored in the entry's own row, with the value it
    names, and nowhere else: ``Lockbox.use`` and ``Lockbox.state`` read it
    there, and a worker seat asks the API for it with the entry's state.

Dependencies:
    - secrets: the random id

Usage:
    from motet.core.security import lockbox_revisions as revisions

    row["revision"] = revisions.new_revision()                # put in the row beside the value

Notes:
    - A revision says only "the same" or "not the same". It carries no
      order, no time and nothing of the value.
"""

from __future__ import annotations

import secrets


def new_revision() -> str:
    """A fresh revision: 16 random bytes as hex. Nothing of the entry's value goes into it."""
    return secrets.token_hex(16)


__all__ = ["new_revision"]
