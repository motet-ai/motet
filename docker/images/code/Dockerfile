# Motet - code image stack
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
#
# The conversation workspace's image: where the agent writes, builds and tests
# its own code, and the stack office skills run on. Python 3.14 with uv and
# pip, Node and npm (with pptxgenjs and docx), git, the GitHub CLI (gh), jq,
# build essentials, LibreOffice (headless), Poppler and pandoc. No Motet code.
#
# Build (from repo root, which is the context: the image copies the SDK's
# python_bytecode.py):
#   docker build -f docker/images/code/Dockerfile -t motet/code-stack:dev .
#
# Its standard library and pip carry unchecked-hash bytecode, and the build
# fails when a source lacks it. What an agent or a skill script installs at run
# time (uv's environments under /scratch) is outside the image and compiled
# where it runs.
#
# The deployer builds it as code-stack:<content hash of Dockerfile, NOTICES and
# python_bytecode.py> and
# pins MOTET_IMAGE_STACK_CODE to that ref; local compose builds the
# code-stack one-shot service.

# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim-bookworm

# uv and Node come from their upstream images, pinned by version and digest.
FROM ghcr.io/astral-sh/uv:0.12.19@sha256:04d046b13e60d6bcec73cbc5e1cad25d680dea90c8573340950a0ac2d1aef424 AS uv
FROM node:22.23.4-bookworm-slim@sha256:de170b39439eb0e5a3444ad7d60b015614a381e10fecae2e30ec9e735122f38d AS node

FROM ${PYTHON_IMAGE}

LABEL org.opencontainers.image.title="motet-code-stack" \
      org.opencontainers.image.description="Motet code image stack" \
      org.opencontainers.image.source="https://github.com/motet-ai/motet-eval" \
      motet.image_stack="code" \
      motet.oss_notices="/usr/share/motet/NOTICES"

# uv runs on the image's own Python and never downloads another. A
# workspace's cache (HOME is /scratch on Firecracker) can sit on another
# filesystem than its environments, so uv copies rather than hardlinks.
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system \
    UV_LINK_MODE=copy \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# Build tools, git and jq; LibreOffice without its GUI; PDF and document tools.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        fonts-dejavu-core \
        fonts-liberation \
        git \
        jq \
        less \
        libreoffice-calc-nogui \
        libreoffice-impress-nogui \
        libreoffice-writer-nogui \
        openssh-client \
        pandoc \
        poppler-utils \
        procps \
        unzip \
        xz-utils \
        zip \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && git config --system init.defaultBranch main \
    && git config --system user.name "Motet workspace" \
    && git config --system user.email "workspace@motet.invalid"

# The GitHub CLI, pinned by version and by the digest of its release tarball for
# each architecture. It reads GH_TOKEN and sends its requests through the proxy
# the environment names, so in a workspace whose person lets it use their
# GitHub account it acts as them without holding their token.
ARG GH_VERSION=2.103.3
ARG GH_SHA256_AMD64=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d
ARG GH_SHA256_ARM64=ee32df2323c8847f5fac6cb6b4b69ca75828e9329a8f22f677021f7b3306ce63
RUN set -e; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) sum="$GH_SHA256_AMD64" ;; \
        arm64) sum="$GH_SHA256_ARM64" ;; \
        *) echo "no pinned gh for $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/gh.tar.gz \
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.tar.gz"; \
    echo "$sum  /tmp/gh.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/gh.tar.gz -C /tmp; \
    install -m 0755 "/tmp/gh_${GH_VERSION}_linux_${arch}/bin/gh" /usr/local/bin/gh; \
    install -D -m 0644 "/tmp/gh_${GH_VERSION}_linux_${arch}/LICENSE" /usr/share/motet/licenses/gh/LICENSE; \
    rm -rf /tmp/gh.tar.gz "/tmp/gh_${GH_VERSION}_linux_${arch}"

# The Google Workspace CLI, pinned by version and by the digest of its release
# tarball for each architecture (a static binary). It holds no account of its
# own, and reads its token from GOOGLE_WORKSPACE_CLI_TOKEN.
ARG GWS_VERSION=0.22.5
ARG GWS_SHA256_AMD64=4db473dde4b1ab872e4ff35d769b0d4af1f1a6441a605e79d5cf8ada9c87e920
ARG GWS_SHA256_ARM64=e700fe63524932b10ec2130b47ece90aa850e66005fe52ccfc4cf8767bf9919a
RUN set -e; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) sum="$GWS_SHA256_AMD64"; target=x86_64 ;; \
        arm64) sum="$GWS_SHA256_ARM64"; target=aarch64 ;; \
        *) echo "no pinned gws for $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/gws.tar.gz \
        "https://github.com/googleworkspace/cli/releases/download/v${GWS_VERSION}/google-workspace-cli-${target}-unknown-linux-musl.tar.gz"; \
    echo "$sum  /tmp/gws.tar.gz" | sha256sum -c -; \
    mkdir /tmp/gws; \
    tar -xzf /tmp/gws.tar.gz -C /tmp/gws; \
    install -m 0755 /tmp/gws/gws /usr/local/bin/gws; \
    install -D -m 0644 /tmp/gws/LICENSE /usr/share/motet/licenses/gws/LICENSE; \
    rm -rf /tmp/gws.tar.gz /tmp/gws

# The JavaScript libraries the office skills write decks and documents with,
# pinned; NODE_PATH lets a script anywhere require them.
ENV NODE_PATH=/usr/local/lib/node_modules
RUN npm install -g --omit=dev --ignore-scripts pptxgenjs@4.0.1 docx@9.11.0 \
    && rm -rf /root/.npm

# Distribution compliance: this image aggregates copyleft Debian packages
# (poppler-utils GPL-2.0, pandoc GPL-2.0+, git GPL-2.0, the GNU toolchain).
# NOTICES points at corresponding source (snapshot.debian.org); the manifests
# record the exact versions shipped.
COPY docker/images/code/NOTICES /usr/share/motet/NOTICES
RUN dpkg-query -W -f='${Package} ${Version} ${Source}\n' | sort > /usr/share/motet/DEBIAN_PACKAGES.txt \
    && pip list --format=freeze > /usr/share/motet/PYTHON_PACKAGES.txt \
    && npm ls -g --json > /usr/share/motet/NPM_PACKAGES.json \
    && uv --version > /usr/share/motet/UV_VERSION.txt \
    && gh --version > /usr/share/motet/GH_VERSION.txt \
    && gws --version > /usr/share/motet/GWS_VERSION.txt

# Fail the build when a tool is missing, and when uv would not run a PEP 723
# script on the image's Python.
RUN set -e; \
    python3 -m venv --help >/dev/null; \
    node --version; npm --version; git --version; jq --version; gh --version | head -n 1; \
    gws --version | head -n 1; \
    node -e 'require("pptxgenjs"); require("docx")'; \
    gcc --version | head -n 1; make --version | head -n 1; \
    soffice --headless --version; pdftotext -v 2>&1 | head -n 1; pandoc --version | head -n 1; \
    printf '# /// script\n# requires-python = ">=3.14"\n# dependencies = []\n# ///\nimport sys\nprint("uv-run-ok", sys.version.split()[0])\n' > /tmp/pep723.py; \
    uv run --no-cache /tmp/pep723.py | grep -qx "uv-run-ok $(python3 -c 'import platform; print(platform.python_version())')"; \
    rm -rf /tmp/pep723.py /root/.config /root/.cache /root/.npm

# Bytecode for the standard library and site-packages, then the check that
# none is missing or stale and that importing pip and venv compiles nothing.
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
RUN python /usr/local/share/motet/python_bytecode.py compile \
    && python /usr/local/share/motet/python_bytecode.py check pip._internal.cli.main venv
