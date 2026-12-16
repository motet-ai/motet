"""
Motet - Security Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-27

Description:
    Security for the Motet distributed framework: HTTP authentication
    (``auth``), the vault and its leases, encryption, rate limiting
    (``ratelimit``), egress controls (``egress``), system principals and
    user grants. Import each from its submodule.

Dependencies:
    - Submodules only; this package module imports nothing

Usage:
    from motet.core.security.auth import extract_principal, require_api_key
    from motet.core.security.ratelimit import RateLimiter
    from motet.core.security.egress import is_host_allowed

Notes:
    - The package module stays empty so a worker that imports one submodule
      (``system_principals``, ``vault_client``) does not load the HTTP stack:
      ``auth`` needs FastAPI, which the slim worker image does not carry.
"""
