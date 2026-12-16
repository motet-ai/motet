"""
Motet - Valkey gateway RESP framers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The reply-end finder and the command parser of the Valkey gateway
    (``motet.core.valkey_gateway.resp``), compiled. ``ReplyParser`` hands
    back each whole reply's original bytes and whether it is a push;
    ``CommandParser`` each whole command as a list of byte-string arguments.

Dependencies:
    - motet_resp._parser: the C extension

Usage:
    Runtime code makes them through ``motet.core.valkey_gateway.resp``
    (``reply_parser()``, ``command_parser()``), which passes the gateway's
    ``ProtocolError``.

Notes:
    - Both parsers are their own iterators: iteration stops at the first
      value not yet whole and goes on after the next ``feed``.
"""

from ._parser import MAX_AGGREGATE_ITEMS, MAX_BULK_BYTES, CommandParser, ReplyParser

__all__ = ["MAX_AGGREGATE_ITEMS", "MAX_BULK_BYTES", "CommandParser", "ReplyParser"]
