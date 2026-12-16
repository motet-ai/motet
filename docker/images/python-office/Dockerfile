# Motet - python-office image stack
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
#
# Curated base for document/PDF skill scripts: LibreOffice (soffice), Poppler
# (pdftoppm), Ghostscript, pandoc, Node (docx npm), uv, and common Python
# office wheels.
#
# Build (from repo root, which is the context: the image copies the SDK's
# python_bytecode.py):
#   docker build -f docker/images/python-office/Dockerfile \
#     -t motet/python-office:dev .
#
# Its standard library and Python packages carry unchecked-hash bytecode,
# compiled in the RUN that installs them, and the build fails when a source
# lacks it or importing the office packages compiles anything.
#
# Pin for Motet workers/API:
#   MOTET_IMAGE_STACK_PYTHON_OFFICE=motet/python-office:dev

# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim-bookworm

# uv comes from its upstream image, pinned by version and digest.
FROM ghcr.io/astral-sh/uv:0.12.19@sha256:04d046b13e60d6bcec73cbc5e1cad25d680dea90c8573340950a0ac2d1aef424 AS uv

FROM ${PYTHON_IMAGE}

LABEL org.opencontainers.image.title="motet-python-office" \
      org.opencontainers.image.description="Motet python-office image stack" \
      org.opencontainers.image.source="https://github.com/motet-ai/motet-eval" \
      motet.image_stack="python-office" \
      motet.oss_notices="/usr/share/motet/NOTICES"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system \
    UV_LINK_MODE=copy \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# LibreOffice headless + PDF/render tools + pandoc + Node for docx-js skills.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        default-jre-headless \
        fonts-dejavu-core \
        fonts-liberation \
        ghostscript \
        libreoffice-calc \
        libreoffice-common \
        libreoffice-impress \
        libreoffice-writer \
        nodejs \
        npm \
        pandoc \
        poppler-utils \
        unzip \
        zip \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
COPY docker/images/python-office/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && python /usr/local/share/motet/python_bytecode.py compile \
    && rm /tmp/requirements.txt \
    && mkdir -p /opt/motet/npm \
    && cd /opt/motet/npm \
    && npm init -y >/dev/null \
    && npm install docx \
    && npm cache clean --force

# Debian Node does not put global modules on the default require path; pin NODE_PATH.
ENV NODE_PATH=/opt/motet/npm/node_modules

# Distribution compliance: this image aggregates copyleft Debian packages
# (ghostscript AGPL-3.0, poppler-utils GPL-2.0, pandoc GPL-2.0+). NOTICES
# points at corresponding source (snapshot.debian.org); the manifests record
# the exact versions shipped.
COPY docker/images/python-office/NOTICES /usr/share/motet/NOTICES
RUN dpkg-query -W -f='${Package} ${Version} ${Source}\n' | sort > /usr/share/motet/DEBIAN_PACKAGES.txt \
    && pip list --format=freeze > /usr/share/motet/PYTHON_PACKAGES.txt \
    && cd /opt/motet/npm \
    && npm ls --json > /usr/share/motet/NPM_PACKAGES.json

# Fail the build early if critical binaries are missing.
RUN soffice --version \
    && pdftoppm -v 2>&1 | head -n 1 \
    && gs --version \
    && pandoc --version | head -n 1 \
    && uv --version \
    && node -e "require('docx'); console.log('docx-npm-ok')" \
    && python -c "import pypdf, docx, openpyxl, pptx; print('python-office-wheels-ok')" \
    && python /usr/local/share/motet/python_bytecode.py check pypdf docx openpyxl pptx

WORKDIR /work
