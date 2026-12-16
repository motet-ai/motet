"""
Motet - Valkey Search Errors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    Typed errors shared by the tenant Valkey Search indexes (memory vectors
    and artifact chunks). A tenant index that does not exist raises
    ``SearchIndexNotProvisioned`` so a search reports "index not provisioned"
    instead of "no results". HTTP routes map it to 503.

Dependencies:
    - None (stdlib only)

Usage:
    from motet.core.distributed.search_errors import (
        SearchIndexNotProvisioned,
        is_missing_index_error,
    )

    try:
        resp = client.execute_command("FT.SEARCH", index_name, query)
    except Exception as exc:
        if is_missing_index_error(exc):
            raise SearchIndexNotProvisioned(f"Search index {index_name} does not exist") from exc
        raise

Notes:
    - ``is_missing_index_error`` matches the missing-index replies of Valkey
      Search ("Index with name ... not found") and RediSearch ("no such
      index", "Unknown Index name"). Any other error is not a missing index.
    - The platform creates tenant indexes (tenant provision, platform boot);
      a seat never runs ``FT.CREATE``.
"""

from __future__ import annotations

import re

_MISSING_INDEX_RE = re.compile(r"no such index|unknown index|index with name .* not found")


class SearchIndexNotProvisioned(RuntimeError):
    """A tenant search index does not exist; the platform creates it."""


def is_missing_index_error(exc: BaseException) -> bool:
    """True when a Valkey Search reply says the queried index does not exist."""
    return _MISSING_INDEX_RE.search(str(exc).lower()) is not None


__all__ = ["SearchIndexNotProvisioned", "is_missing_index_error"]
