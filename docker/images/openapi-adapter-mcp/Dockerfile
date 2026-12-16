# Motet - OpenAPI adapter MCP stdio sidecar (generic, lightweight)
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
#
# Author: Matt Chisholm <matt@motet.dev>
# Created: 2026-04-07
# Last Modified: 2026-11-10
#
# Description:
#   Small image for running openapi_adapter_server.py under Motet MCP Docker stdio.
#   Only fastmcp + httpx + PyYAML; no full Motet runtime. OpenAPI spec Redis caching
#   is skipped automatically (lazy import of motet.core.distributed.redis_manager fails).
#
# Dependencies:
#   - requirements.txt in this directory
#   - motet/core/mcp/adapters/openapi_adapter_server.py (copied at build)
#
# Build (repo root):
#   docker build -t motet-openapi-adapter-mcp:local \
#     -f docker/images/openapi-adapter-mcp/Dockerfile .
#
# Use in config/operator_mcp_servers.yaml:
#   exec_image: motet-openapi-adapter-mcp:local
#   command: python
#   args:
#     - /app/motet/core/mcp/adapters/openapi_adapter_server.py
#     - --openapi-url ...
#     - --base-url ...

# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

COPY docker/images/openapi-adapter-mcp/requirements.txt /tmp/requirements.txt
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && python /usr/local/share/motet/python_bytecode.py compile

RUN mkdir -p /app/motet/core/mcp/adapters
COPY motet/core/mcp/adapters/openapi_adapter_server.py \
    motet/core/mcp/adapters/openapi_request_safety.py \
    /app/motet/core/mcp/adapters/
# The server runs as a script (never cached); its helper is imported beside it.
RUN python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet --sys-path /app/motet/core/mcp/adapters \
        httpx yaml fastmcp openapi_request_safety
