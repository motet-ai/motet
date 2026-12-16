#!/usr/bin/env bash
set -euo pipefail

export DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-noninteractive}

apt-get update
apt-get install -y --no-install-recommends \
    curl \
    git \
    openssh-client \
    ca-certificates \
    tmux \
    ffmpeg
rm -rf /var/lib/apt/lists/*

mkdir -p /tmp/tmux-data /tmp/tmux-locks

pip install --no-cache-dir --require-hashes --no-deps -r /app/docker/locked/test.txt
pip check
