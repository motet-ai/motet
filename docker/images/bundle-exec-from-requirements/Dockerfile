# Motet - Bundle exec image: an image stack plus a bundle's requirements
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
#
# The image a skill workspace runs. Publish builds it on the deployer
# worker (motet.core.bundles.bundle_image_build) for a bundle whose
# config/exec.yaml declares requirements_path and no oci_image_ref of its own.
# BASE_IMAGE is the bundle's image stack (base_image_stack or
# runtime_capabilities): CPython with pip and venv, the stacks' Python (3.14).
#
# The build context is a scratch directory holding only requirements.in (the
# bundle's requirements file), inline.json (each skill script's path, its
# '# /// script' block and its lockfile, no line of its code), bundle-build.txt,
# build_bundle_env.py, python_bytecode.py and build_inline_env.py (from
# motet-sdk/src/motet_sdk/bundle_build/). No bundle code runs.
#
# The resolve stage runs the same build step as a hosted bundle's worker image:
# resolution constrained to the stack's own packages, hash-pinned, wheels only;
# install of what the stack lacks into /opt/bundle; pip check; pip-audit (a
# HIGH or CRITICAL finding with a fixed version fails the build); a CycloneDX
# SBOM; then python_bytecode.py, on the stack's interpreter, compiles the
# prefix to unchecked-hash .pyc. The tools stay in that stage. The image gets
# the audited prefix, its record in /opt/bundle.meta, and a .pth that puts the
# prefix after site-packages, so a stack package always wins; its last step
# fails the build when a source in the prefix lacks bytecode matching its
# bytes (the stack checks its own library when it is built).
#
# The resolve stage also builds the skill scripts' inline (PEP 723)
# dependencies: each block resolved with uv's script mode, its wheels
# downloaded by hash into /opt/bundle.wheels, installed alone, checked and
# audited (build_inline_env.py --build); a script whose requires-python
# excludes the stack's Python gets the one inline.json names installed into
# /opt/bundle.python first. A bundle with such scripts is built
# to the exec-inline target: the exec image plus the wheels, uv set offline on
# them, and a check that what uv run would install from them is exactly what
# was audited (build_inline_env.py --check).
#
# By hand (the same context the deployer assembles):
#   scripts/bundle_exec_docker_build.sh <requirements file> <image:tag> [inline.json]

ARG BASE_IMAGE=python:3.14-slim

FROM ${BASE_IMAGE} AS resolve
WORKDIR /work
COPY bundle-build.txt requirements.in build_bundle_env.py build_inline_env.py python_bytecode.py inline.json /work/
RUN python -m venv /opt/bundle-tools \
    && /opt/bundle-tools/bin/pip install --no-cache-dir --require-hashes --no-deps -r /work/bundle-build.txt
RUN python /work/build_bundle_env.py --tools /opt/bundle-tools/bin --work /work --prefix /opt/bundle --meta /opt/bundle.meta \
    && python /work/python_bytecode.py compile --only-trees /opt/bundle
RUN python /work/build_inline_env.py --build --tools /opt/bundle-tools/bin --work /work \
        --wheels /opt/bundle.wheels --pythons /opt/bundle.python --meta /opt/bundle.meta \
    && mkdir -p /opt/bundle.wheels /opt/bundle.python

FROM ${BASE_IMAGE} AS exec
ARG REQUIREMENTS_SHA256=
ARG BASE_IMAGE_STACK=
LABEL motet.bundle.exec.requirements.sha256="${REQUIREMENTS_SHA256}" \
      motet.bundle.exec.base_image_stack="${BASE_IMAGE_STACK}"
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=resolve /opt/bundle /opt/bundle
COPY --from=resolve /opt/bundle.meta /opt/bundle.meta
RUN --mount=type=bind,source=python_bytecode.py,target=/tmp/motet-bytecode/python_bytecode.py \
    python -c "import pathlib, sysconfig; pathlib.Path(sysconfig.get_paths()['purelib'], 'zz-motet-bundle.pth').write_text('/opt/bundle\n')" \
    && python -m pip check --disable-pip-version-check \
    && python /tmp/motet-bytecode/python_bytecode.py check --only-trees --tree /opt/bundle
WORKDIR /work

# A bundle whose skill scripts declare packages in '# /// script' blocks: the
# wheels publish resolved, uv held offline on them, and the check that uv run
# installs exactly the audited set. HOME is /scratch in a workspace, so the
# cache lives on the workspace's volume.
FROM exec AS exec-inline
COPY --from=resolve /opt/bundle.wheels /opt/bundle.wheels
COPY --from=resolve /opt/bundle.python /opt/bundle.python
ENV UV_OFFLINE=1 \
    UV_NO_INDEX=1 \
    UV_FIND_LINKS=/opt/bundle.wheels \
    UV_CACHE_DIR=/scratch/.cache/uv \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_INSTALL_DIR=/opt/bundle.python \
    UV_PYTHON_PREFERENCE=system
RUN --mount=type=bind,source=build_inline_env.py,target=/tmp/motet-inline/build_inline_env.py \
    --mount=type=bind,source=build_bundle_env.py,target=/tmp/motet-inline/build_bundle_env.py \
    python /tmp/motet-inline/build_inline_env.py --check --meta /opt/bundle.meta --wheels /opt/bundle.wheels
