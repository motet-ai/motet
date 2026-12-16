#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-noninteractive}

# curl for the container healthcheck. Every locked package installs from a
# prebuilt wheel: no compiler. --only-binary makes a future dependency that
# needs one fail here.
apt-get update
apt-get install -y --no-install-recommends \
    ca-certificates \
    curl
rm -rf /var/lib/apt/lists/*
pip install --no-cache-dir --require-hashes --no-deps --only-binary :all: -r /app/docker/locked/api.txt
pip check
