"""
Motet SDK - CLI Logging Configuration

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Shared logging configuration for every ``motet`` module: the root
    logger is wired to click-log so ``-v`` / ``--quiet`` control it, and
    structlog renders through it. Import it before any other CLI module so
    the handlers exist when they log.

Dependencies:
    - click_log: the root logger's click-aware handler and level options
    - structlog: structured log rendering for the CLI

Usage:
    from motet_sdk.cli._logging import logger

Notes:
    - Tracebacks render as plain text (frames and the exception), never with
      local variables.
    - Imported for its side effect by ``motet_sdk.cli``; nothing else configures logging in the CLI.
"""

import logging
import structlog
import click_log

# Create root logger and configure with click-log
logger = logging.getLogger()
click_log.basic_config(logger)

# Set default level to ERROR (suppress debug/info by default)
logger.setLevel(logging.ERROR)

# Reset structlog defaults to ensure clean state
try:
    structlog.reset_defaults()
except:
    pass

# Configure structlog to use Python logging backend
structlog.configure(
    wrapper_class=structlog.stdlib.BoundLogger,
    processors=[
        structlog.stdlib.filter_by_level,  # CRITICAL: Filter based on Python logging level
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        # Plain tracebacks: frames and the exception, never local variables.
        structlog.dev.ConsoleRenderer(exception_formatter=structlog.dev.plain_traceback),
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=False,  # Don't cache so our config takes effect
)

# Also set logging levels for known noisy loggers
logging.getLogger('motet.core.commands').setLevel(logging.ERROR)
logging.getLogger('motet.core.distributed').setLevel(logging.ERROR)


