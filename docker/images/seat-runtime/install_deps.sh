#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-noninteractive}

apt-get update
apt-get install -y --no-install-recommends \
    ca-certificates \
    curl
rm -rf /var/lib/apt/lists/*

pip install --no-cache-dir --require-hashes --no-deps -r /app/docker/locked/seat-runtime.txt
pip check
