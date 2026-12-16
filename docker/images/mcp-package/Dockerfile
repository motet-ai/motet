# Motet - An organization's MCP server from a PyPI or npm package
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
#
# The image an MCP server seat runs for a server an organization adds from a
# registry package (server.yaml source: {kind: pypi | npm, package, version}).
# Publish builds it on the platform worker (motet.core.mcp.package_build),
# target `pypi` or `npm`, from a scratch context holding only the two build
# scripts in this folder and the SDK's python_bytecode.py
# (motet-sdk/src/motet_sdk/bundle_build/). No code the package ships runs at
# build time:
#
#   pypi  uv resolves `package==version` for the base's Python, hash-pinned and
#         wheels only, into a venv at /opt/mcp (pip --require-hashes --no-deps),
#         then pip check. Its console scripts are in /opt/mcp/bin. The venv's
#         packages and the base's standard library get unchecked-hash bytecode
#         (python_bytecode.py, on the base's interpreter), checked in the final
#         stage, so the server compiles nothing at start.
#   npm   npm resolves `package@version` to a lockfile, then `npm ci` installs
#         it with integrity hashes and install scripts off. Its bin entries are
#         in /opt/mcp/node_modules/.bin.
#
# Each writes /opt/mcp.meta/summary.json (the installed packages, the
# package's executables, the SBOM's sha256) and a CycloneDX SBOM. The
# platform audits the packages with OSV after the build. The final stage is
# the base with /opt/mcp and /opt/mcp.meta: the seat runs it as its root,
# with the server's command /opt/mcp/bin/<bin> or /opt/mcp/node_modules/.bin/<bin>.
#
# By hand (the pypi target also needs python_bytecode.py in the context):
#   docker build --target npm --build-arg PACKAGE=@modelcontextprotocol/server-everything \
#     --build-arg VERSION=2025.9.25 -t local/mcp-everything docker/images/mcp-package

ARG PYTHON_BASE=python:3.14-slim-bookworm@sha256:3fe1a0b6c2d6b2ebb572906cdabeca75aeb558c0c17db5ffefbcf8094871c32b
ARG NODE_BASE=node:22.23.4-bookworm-slim@sha256:de170b39439eb0e5a3444ad7d60b015614a381e10fecae2e30ec9e735122f38d

FROM ghcr.io/astral-sh/uv:0.12.19@sha256:04d046b13e60d6bcec73cbc5e1cad25d680dea90c8573340950a0ac2d1aef424 AS uv

FROM ${PYTHON_BASE} AS pypi-resolve
ARG PACKAGE
ARG VERSION
COPY --from=uv /uv /usr/local/bin/uv
COPY build_pypi.py python_bytecode.py /work/
ENV UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
RUN python /work/build_pypi.py --package "${PACKAGE}" --version "${VERSION}" --work /work \
        --prefix /opt/mcp --meta /opt/mcp.meta \
    && python /work/python_bytecode.py compile --only-trees /opt/mcp

FROM ${PYTHON_BASE} AS pypi
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=pypi-resolve /opt/mcp /opt/mcp
COPY --from=pypi-resolve /opt/mcp.meta /opt/mcp.meta
RUN --mount=type=bind,source=python_bytecode.py,target=/tmp/motet-bytecode/python_bytecode.py \
    python /tmp/motet-bytecode/python_bytecode.py compile \
    && python /tmp/motet-bytecode/python_bytecode.py check --tree /opt/mcp

FROM ${NODE_BASE} AS npm-resolve
ARG PACKAGE
ARG VERSION
COPY build_npm.mjs /work/
ENV NPM_CONFIG_IGNORE_SCRIPTS=true NPM_CONFIG_FUND=false NPM_CONFIG_AUDIT=false NPM_CONFIG_UPDATE_NOTIFIER=false
RUN node /work/build_npm.mjs --package "${PACKAGE}" --version "${VERSION}" --prefix /opt/mcp --meta /opt/mcp.meta

FROM ${NODE_BASE} AS npm
ENV NODE_ENV=production
COPY --from=npm-resolve /opt/mcp /opt/mcp
COPY --from=npm-resolve /opt/mcp.meta /opt/mcp.meta
