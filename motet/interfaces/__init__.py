"""
Motet - Interfaces Module

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Interface layer for the Motet distributed framework: the FastAPI HTTP
    app, the internal HTTP surface, REST API routers, and session management.
    The operator CLI is ``motet`` in the SDK (``motet_sdk.cli``).

Dependencies:
    - HTTP interface with FastAPI
    - Session management

Usage:
    from motet.interfaces import http

    app = http.app

Notes:
    - Importing this package loads nothing eagerly: API images load
      ``motet.interfaces.http`` without installing motet_sdk.
"""
