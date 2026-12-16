"""
Motet - Shared Constants

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Centralized constants and default values for the Motet runtime.
    Eliminates magic numbers and hardcoded strings scattered across modules.

Usage:
    from motet.core.constants import DEFAULT_REDIS_URL, REDIS_MAX_CONNECTIONS
    from motet.core.constants import DEFAULT_FUNCTION_DISCOVERY_INDEX

Notes:
    - All defaults can be overridden via Config (environment variables)
    - Constants here are compile-time defaults, not runtime config
    - REDIS_MAX_CONNECTIONS default (1250) targets worker processes with high
      worker concurrency + BLPOP wait headroom. Size as
      ``--max-async-tasks`` + REDIS_PARK_HEADROOM per process; keep fleet
      pools under Redis maxclients. Override per deploy via
      MOTET_REDIS_MAX_CONNECTIONS (API processes can use a lower value).
"""

# ---------------------------------------------------------------------------
# Redis
# ---------------------------------------------------------------------------
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
REDIS_MAX_CONNECTIONS = 1250
REDIS_PARK_HEADROOM = 32
REDIS_PUBSUB_MAX_CONNECTIONS = 32
# redis-py 8 defaults socket_timeout to 5s at the connection level. That is
# below the 15s task-control BLPOP park chunk and a Valkey BGSAVE fork pause,
# so parked waits and stall-window reads would raise TimeoutError. Every
# client factory sets this explicit read timeout instead (override with
# MOTET_REDIS_SOCKET_TIMEOUT / MOTET_REDIS_SOCKET_CONNECT_TIMEOUT).
REDIS_SOCKET_TIMEOUT = 30.0
REDIS_SOCKET_CONNECT_TIMEOUT = 10.0
REDIS_RETRY_ON_TIMEOUT = True

# ---------------------------------------------------------------------------
# HTTP client limits (for built-in tools)
# ---------------------------------------------------------------------------
HTTP_MAX_CONNECTIONS = 20
HTTP_MAX_KEEPALIVE_CONNECTIONS = 10

# ---------------------------------------------------------------------------
# Circuit breaker defaults (also in Config for override)
# ---------------------------------------------------------------------------
DEFAULT_CIRCUIT_BREAKER_FAILURE_THRESHOLD = 5
DEFAULT_CIRCUIT_BREAKER_TIMEOUT_SECONDS = 60

# ---------------------------------------------------------------------------
# Distributed command execution
# ---------------------------------------------------------------------------
DEFAULT_COMMAND_TIMEOUT_SECONDS = 60
DEFAULT_COMMAND_MAX_RETRIES = 2

# ---------------------------------------------------------------------------
# Agent turns
# ---------------------------------------------------------------------------
#: Tool rounds an agent turn may take when its agent sets no ``max_iterations``.
#: A backstop: the turn's cost, prompt-token, tool-time and stall rails are what
#: stop a long turn. Model calls default to three per round.
AGENT_MAX_ITERATIONS = 100
# Task name for process_distributed_command. Communicator wait, the
# result-wake hook, and enqueue sites must share this string —
# renaming it in one place only hangs every parent wait (ADR-0131).
PROCESS_COMMAND_TASK = "imf.commands.process"

# ---------------------------------------------------------------------------
# Function discovery
# ---------------------------------------------------------------------------
# Base FT index name (MOTET_FUNCTION_DISCOVERY_VALKEY_INDEX overrides it); a
# tenant's index is "<base>_<tenant_id>", which the Valkey gateway's search
# rules match.
DEFAULT_FUNCTION_DISCOVERY_INDEX = "imf_function_discovery_idx"
# Local manifest directory the workers share (MOTET_FUNCTION_DISCOVERY_PERSIST_DIR).
DEFAULT_FUNCTION_DISCOVERY_PERSIST_DIR = "/tmp/imf_function_discovery_shared"

# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------
DEFAULT_RATE_LIMIT_PER_MINUTE = 300
