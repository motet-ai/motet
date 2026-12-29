"""
Motet - Internal HTTP app: platform-network-only routes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    A second FastAPI app the API process serves on its own port
    (``MOTET_VAULT_RECORD_PORT``, default 8010), next to the public app.
    The port is not published by Compose and not behind nginx, so only
    containers on the platform's network reach it. It serves the vault
    record (``POST /api/v1/vault/record``) for processes that hold the
    vault master key but no database URL; the public app does not mount
    that route. ``GET /open-requests`` says how many requests the process
    is in the middle of that a stop would lose, for a deploy that waits for
    them before it stops this API.

Dependencies:
    - fastapi: the app
    - motet.interfaces.api.v1.vault: ``record_router``
    - motet.interfaces.api.shared.open_requests: the count, kept by the public app's middleware

Usage:
    # motet.server runs it beside the public app:
    python -m motet.server --host 0.0.0.0 --port 8000   # also listens on 8010

Notes:
    - No docs or OpenAPI routes, no auth middleware: the record route checks
      its own master-key signature.
    - ``MOTET_VAULT_RECORD_PORT=0`` turns the listener off.
"""

from __future__ import annotations

from typing import Dict

from fastapi import FastAPI

from .api.shared.open_requests import open_request_count
from .api.v1.vault import record_router


def create_internal_app() -> FastAPI:
    """The internal app: the vault record route and the count of open requests."""
    internal = FastAPI(title="Motet internal", docs_url=None, redoc_url=None, openapi_url=None)
    internal.include_router(record_router)

    @internal.get("/open-requests")
    async def open_requests() -> Dict[str, int]:
        """How many requests and jobs under way a stop would lose."""
        return {"open": open_request_count()}

    return internal


app = create_internal_app()

__all__ = ["app", "create_internal_app"]
