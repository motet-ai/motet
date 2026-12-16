"""
Motet - Event handlers: delivering events to bundle event handlers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    The platform side of bundle event handlers (``@motet.on``): the
    tenant's durable event stream, the handlers derived from its
    installs, the matching pass and the deliveries that run batches
    through ``core.event_handler_invoke``, and the tenant's webhook
    sources, whose verified deliveries are appended to the stream.

Dependencies:
    - motet.core.event_handlers.keys: keys and settings
    - motet.core.event_handlers.installed: a tenant's handlers and their control
    - motet.core.event_handlers.delivery: matching, delivery, retries, dead letter, replay
    - motet.core.event_handlers.webhooks: webhook sources and receiving their deliveries

Usage:
    from motet.core.event_handlers.delivery import match_once
    from motet.core.event_handlers.installed import tenant_handlers

Notes:
    - Only the platform worker runs the pass and the deliveries; seats
      only append to the stream.
"""
