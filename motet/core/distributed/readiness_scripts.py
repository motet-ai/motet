"""
Motet - Readiness Scripts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The Lua script a worker runs on its own readiness row at the start and
    the end of every command: move ``active_commands`` by one and stamp
    ``last_heartbeat`` and ``last_command_at``, only when the row exists,
    and never below zero. One round trip where a read and a write were
    two. It lives in its own small module so the Valkey gateway can put
    its SHA on the script allowlist without importing the readiness
    service.

Dependencies:
    - hashlib: the script's SHA, which seats send as ``EVALSHA``

Usage:
    from motet.core.distributed.readiness_scripts import (
        ADJUST_ACTIVE_COMMANDS_SCRIPT, ADJUST_ACTIVE_COMMANDS_SHA, ROW_MISSING,
    )

    pipe.evalsha(ADJUST_ACTIVE_COMMANDS_SHA, 1, registration_key, delta, now)

Notes:
    - KEYS[1] is the worker's registration hash; ARGV[1] the delta (1 or
      -1), ARGV[2] the time to stamp. It returns ``ROW_MISSING`` (-1) when
      the row does not exist (and writes nothing), else the new count.
    - The script touches only KEYS[1]. The gateway checks that key against
      the seat's rules like any other command, so a seat can run it only on
      its own row.
"""

from __future__ import annotations

import hashlib

ROW_MISSING = -1

ADJUST_ACTIVE_COMMANDS_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
local delta = tonumber(ARGV[1])
if delta < 0 then
  local current = tonumber(redis.call('HGET', KEYS[1], 'active_commands') or '0') or 0
  if current <= 0 then
    redis.call('HSET', KEYS[1], 'last_heartbeat', ARGV[2], 'last_command_at', ARGV[2])
    return 0
  end
end
local count = redis.call('HINCRBY', KEYS[1], 'active_commands', delta)
redis.call('HSET', KEYS[1], 'last_heartbeat', ARGV[2], 'last_command_at', ARGV[2])
return count
"""

ADJUST_ACTIVE_COMMANDS_SHA = hashlib.sha1(ADJUST_ACTIVE_COMMANDS_SCRIPT.encode()).hexdigest()

__all__ = ["ADJUST_ACTIVE_COMMANDS_SCRIPT", "ADJUST_ACTIVE_COMMANDS_SHA", "ROW_MISSING"]
