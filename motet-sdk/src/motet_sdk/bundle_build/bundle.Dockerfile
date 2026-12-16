# Motet SDK - A Python bundle's image: the runtime's interpreter plus the bundle's packages
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Apache License, Version 2.0.
#
# The one recipe for a Python runtime's bundle image (`runtime: python3.14`).
# The platform builds it at publish (motet.core.bundles.bundle_image_build) and
# `motet bundle check` builds it on a laptop or in CI, with the same build
# arguments over the same scratch context: requirements.in (the bundle's
# worker_requirements_path), this release's SDK as a wheel (sdk/), and
# bundle-build.txt, build_bundle_env.py and python_bytecode.py (all beside
# this file). No bundle code enters the build; the code arrives with the
# package when a seat wakes.
#
# BUNDLE_BASE_IMAGE is the runtime's interpreter-only base: the platform's
# CPython at /opt/python/<minor> and nothing a bundle imports (the
# bundle-base-py314 target of docker/images/worker/Dockerfile in the Motet
# repository, published as <registry>/bundle-base:py3.14-<tag>).
#
# The resolve stage resolves the SDK wheel and the requirements together for
# that interpreter (hash-pinned, wheels only, so no package build code runs),
# installs all of it into /opt/bundle, runs pip check on it, audits with
# pip-audit (a HIGH or CRITICAL finding with a fixed version fails the build)
# and writes a CycloneDX SBOM. Then python_bytecode.py, on the base's own
# interpreter, rewrites the bytecode pip left (timestamp-based, valid only
# while every source keeps its modification time) as unchecked-hash .pyc
# beside every .py in /opt/bundle, so the bundle process (read-only packages,
# nowhere to write bytecode) compiles none of them at start. The tools stay in
# that stage. The image gets /opt/bundle and its record in /opt/bundle.meta.
# Nothing in it names a bundle, so bundles with the same requirements share
# one image. The last steps fail the build when a source in /opt/bundle or
# the interpreter's own library lacks bytecode matching its bytes or when
# importing the SDK's host compiles anything, start the SDK's host the way a
# seat does (isolated, /opt/bundle the only path entry) and refuse a base
# whose Python is not BUNDLE_RUNTIME's.
#
# Build with --provenance=false: an attestation records build-time detail and
# would give identical content a new digest, so a new pin.

ARG BUNDLE_BASE_IMAGE

FROM ${BUNDLE_BASE_IMAGE} AS bundle-resolve
WORKDIR /work
COPY bundle-build.txt requirements.in build_bundle_env.py python_bytecode.py /work/
COPY sdk /work/sdk
RUN python3 -m venv /opt/bundle-tools \
    && /opt/bundle-tools/bin/pip install --no-cache-dir --disable-pip-version-check --require-hashes --no-deps \
        -r /work/bundle-build.txt
RUN python3 /work/build_bundle_env.py --tools /opt/bundle-tools/bin --work /work --prefix /opt/bundle \
        --meta /opt/bundle.meta --sdk "$(ls /work/sdk/*.whl)" \
    && python3 /work/python_bytecode.py compile --only-trees /opt/bundle

FROM ${BUNDLE_BASE_IMAGE} AS bundle
ARG BUNDLE_RUNTIME=python3.14
COPY --from=bundle-resolve /opt/bundle /opt/bundle
COPY --from=bundle-resolve /opt/bundle.meta /opt/bundle.meta
# For what the bundle's code starts itself (a child interpreter); the bundle process names its path outright.
ENV PYTHONPATH=/opt/bundle
LABEL dev.motet.bundle.runtime="${BUNDLE_RUNTIME}"
RUN --mount=type=bind,source=python_bytecode.py,target=/tmp/motet-bytecode/python_bytecode.py \
    { test "python$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')" = "${BUNDLE_RUNTIME}" \
        || { echo "the base image's Python is $(python3 --version), not ${BUNDLE_RUNTIME}'s" >&2; exit 1; }; } \
    && python3 /tmp/motet-bytecode/python_bytecode.py check --tree /opt/bundle --sys-path /opt/bundle \
        motet_sdk.process.host motet_sdk.process.init \
    && python3 -I -S -c "import sys; sys.path.insert(0, '/opt/bundle'); import motet_sdk.process.host, motet_sdk.process.init; assert motet_sdk.__file__.startswith('/opt/bundle/'), motet_sdk.__file__"
