# Motet worker images: the whole worker chain in one file.
#
# Every worker type is a target. Each *-deps stage adds only what its type
# needs on top of its parent; Python packages come from the one uv.lock
# (docker/locked/<group>.txt), so a child installs only the packages its
# parent lacks and can never change a parent's pins.
#
#   ${PYTHON_IMAGE} (default python:3.14-slim)
#   ├─ motet-resp-wheel  gcc + docker/locked/resp-build.txt: the wheel of motet-resp, the
#   │                    Valkey gateway's compiled RESP framers (no image ships this stage)
#   └─ base-deps      docker/locked/base.txt (taskiq, redis, pydantic, httpx, uvloop, ...)
#                     + the motet-resp wheel                                         → target worker-base
#      └─ core-deps    + docker/locked/core.txt (psycopg, FastAPI, cron)
#         ├─ platform-deps  + docker CLI, git, cosign                                  → target platform
#         └─ worker-deps    + Chromium libs, docker/locked/worker.txt (LLM SDKs,
#            │                mcp, documents), NLTK, Playwright Chromium               → target worker
#            └─ media-deps  + ffmpeg, Whisper when INSTALL_WHISPER=1                   → target media
#   ${BUNDLE_OS_IMAGE} (Ubuntu 24.04, the Firecracker guest's distribution)
#   ├─ bundle-base-py314    + the Python 3.14 root at /opt/python/3.14, nothing else → target bundle-base-py314
#   └─ bundle-base-node-26  + Node 26 at /opt/node/26, npm, the packed @motet/sdk,
#                             the Python 3.14 root and the Python SDK
#                             (/opt/motet/sdk-python) its container's init runs   → target bundle-base-node-26
#
# The platform owns one interpreter per bundle runtime. Node (one build per
# major, at /opt/node/<major>) comes from the pinned node-26 stage. Python (one root per minor, at /opt/python/<minor>) is the pinned
# official image's CPython, made to stand on its own at the root by
# build_python_root.sh: its Debian libraries sit in the root's lib, so the same
# bytes run on Ubuntu's glibc in bundle-base-py314 and in the guest. worker-base
# carries every root: a Firecracker bundle seat runs on worker-base's rootfs,
# and a bundle's process runs on its runtime's root, patched with each
# release's goldens. Each runtime has its own base image for Docker, with only
# its own interpreter on the PATH (a Node base adds the Python 3.14 root its
# container's init, the developer loop's stand-in and the base identity run on).
#
# Each runtime target writes its name to /etc/motet/image-target: the worker
# reads it to know which components it implements
# (motet.core.workers.components), and `python -m motet.core.workers.components
# check` fails the build when the target's requirements (ffmpeg for media, the
# LLM SDKs for core) are missing.
#
# A hosted bundle's image builds on its runtime's released base with the recipe
# the SDK ships (motet-sdk/src/motet_sdk/bundle_build/bundle.Dockerfile, or
# bundle-node.Dockerfile): the platform at publish
# (motet.core.bundles.bundle_image_build), `motet bundle check` on a laptop or
# in CI. A Python bundle's base is the interpreter alone and its image holds
# its own SDK and packages, so a platform release leaves bundle images (and
# their pins) alone; a new interpreter pin makes a new base.
#
# Build one type:
#   docker build -f docker/images/worker/Dockerfile --target worker -t motet-worker .
# BuildKit builds only the stages a target needs, and a stage two targets share
# is built once and cached, so platform and worker share their base and core layers.
#
# Phase B (EC2): --target <type>-deps → {prefix}/<type>-deps:<lockhash>, then
# --target <type> --build-arg <TYPE>_DEPS_IMAGE=<that ref> for the thin runtime.
# Motet source is only ever copied in a runtime stage.
#
# Bytecode is baked (motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py): each deps stage
# compiles the standard library and the packages it installs, in the RUN that
# installs them, to unchecked-hash .pyc files, so a child stage writes only the
# bytecode for what it added; each runtime target compiles /app/motet and the
# installed SDK after copying them and ends with a check that fails the build
# when a source lacks matching bytecode or importing the entry compiles anything.
# Nothing may change a compiled .py after its stage's last compile.
#
# The DEPS ARGs must be declared before the first FROM so BuildKit can
# substitute them into the runtime FROM lines.

ARG WORKER_BASE_DEPS_IMAGE=base-deps
ARG PLATFORM_DEPS_IMAGE=platform-deps
ARG WORKER_DEPS_IMAGE=worker-deps
ARG MEDIA_DEPS_IMAGE=media-deps
# The platform's Node 26 (the official build).
ARG NODE26_IMAGE=node:26.13.0-trixie-slim@sha256:5adad64f9a1fca2d51972caa65983634c8a774eb300d72b20f7f2a0f60368072
# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim
# The platform's Python 3.14 root for bundles (the official build), apart from
# PYTHON_IMAGE: the runtime's own Python moves on its own.
ARG BUNDLE_PYTHON314_IMAGE=python:3.14.10-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
# What every bundle base is built on: the distribution (and so the glibc) of the
# Firecracker guest's seed, so a package chosen at build loads on a seat.
ARG BUNDLE_OS_IMAGE=ubuntu:24.04@sha256:fe81560990fae86dc4743202b2cb4d3df98d0bcf949173cecef15ce1127ef852

FROM ${NODE26_IMAGE} AS node-26

# --- the platform's Python 3.14 root: /opt/python/3.14 -------------------------
# The interpreter and its standard library, relocated from the official image's
# /usr/local with the Debian libraries it loads (build_python_root.sh). No pip
# and no packages: what a bundle imports is the bundle's.
FROM ${BUNDLE_PYTHON314_IMAGE} AS python-314-root
RUN apt-get update \
    && apt-get install -y --no-install-recommends patchelf \
    && rm -rf /var/lib/apt/lists/*
COPY docker/images/worker/build_python_root.sh /tmp/build_python_root.sh
RUN sh /tmp/build_python_root.sh /opt/python/3.14

# --- motet-resp: the gateway's compiled RESP framers, as a wheel -------------
# The gateway (it runs from worker-base on every host) and the seats frame RESP
# with this C extension. It is compiled here, on the same PYTHON_IMAGE as
# base-deps, and base-deps installs only the wheel: no compiler in an image.
FROM ${PYTHON_IMAGE} AS motet-resp-wheel
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY docker/locked/resp-build.txt /tmp/resp-build.txt
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/resp-build.txt
COPY motet-resp /src/motet-resp
RUN pip wheel --no-cache-dir --no-deps --no-build-isolation --wheel-dir /wheels /src/motet-resp

# --- base: the slim profile every worker type builds on ----------------------
FROM ${PYTHON_IMAGE} AS base-deps
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY docker/locked/base.txt /app/docker/locked/base.txt
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
RUN --mount=type=bind,from=motet-resp-wheel,source=/wheels,target=/tmp/motet-resp-wheels \
    pip install --no-cache-dir --require-hashes --no-deps -r /app/docker/locked/base.txt \
    && pip install --no-cache-dir --no-deps /tmp/motet-resp-wheels/*.whl \
    && pip check \
    && python /usr/local/share/motet/python_bytecode.py compile

# --- core: what the platform and standard workers share (no LLM SDKs) --------
FROM base-deps AS core-deps
COPY docker/locked/core.txt /app/docker/locked/core.txt
RUN pip install --no-cache-dir --require-hashes --no-deps -r /app/docker/locked/core.txt \
    && pip check \
    && python /usr/local/share/motet/python_bytecode.py compile

# --- platform worker: lifecycle, deploys, hosted bundle builds ---------------
FROM core-deps AS platform-deps
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git docker.io docker-cli \
    && rm -rf /var/lib/apt/lists/*
# BuildKit client: hosted bundle images build the bundle target of the SDK's
# bundle.Dockerfile, which needs BuildKit to skip the stages it does not use.
COPY --from=docker/buildx-bin:0.35.0 /buildx /usr/local/lib/docker/cli-plugins/docker-buildx
# cosign: a tenant's MCP server image is checked for its signature at publish
# (motet.core.bundles.image_signatures). Pinned by the release's published checksums.
ARG TARGETARCH
ARG COSIGN_VERSION=3.1.3
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in \
      amd64) sum=4629c757b7618056f8ddd7e2625ae9fdd94c0372a65049520bc7d9df9efc7f71 ;; \
      arm64) sum=c5d324e091826b0d7a78eb16fef316450b4eb9aaec045611c08ba06f5e73220a ;; \
      *) echo "cosign: no pinned checksum for ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /usr/local/bin/cosign \
      "https://github.com/sigstore/cosign/releases/download/v${COSIGN_VERSION}/cosign-linux-${TARGETARCH:-amd64}"; \
    echo "${sum}  /usr/local/bin/cosign" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/cosign

# --- standard worker: browser, documents --------------------------------------
FROM core-deps AS worker-deps
ENV DISPLAY=:99 \
    PLAYWRIGHT_HEADLESS=true \
    PLAYWRIGHT_BROWSERS_PATH=/tmp/playwright-browsers \
    CHROME_BIN=/usr/local/bin/chromium \
    CHROME_PATH=/usr/local/bin/chromium \
    CHROME_FLAGS="--no-sandbox --disable-setuid-sandbox --disable-dev-shm-usage --disable-gpu --remote-debugging-port=9222" \
    NODE_ENV=production \
    DEBIAN_FRONTEND=noninteractive
COPY docker/locked/worker.txt /app/docker/locked/worker.txt
COPY docker/images/worker/install_deps.sh /tmp/install_deps.sh
RUN bash /tmp/install_deps.sh && rm /tmp/install_deps.sh \
    && python /usr/local/share/motet/python_bytecode.py compile
# NLTK corpora (wordnet / omw-1.4)
COPY docker/images/worker/preload_hf_models.sh /tmp/preload_hf_models.sh
RUN bash /tmp/preload_hf_models.sh && rm /tmp/preload_hf_models.sh
# Playwright Chromium, linked to /usr/local/bin/chromium
COPY docker/images/worker/configure_runtime.sh /tmp/configure_runtime.sh
RUN bash /tmp/configure_runtime.sh && rm /tmp/configure_runtime.sh

# --- media worker: the core.media component (video derivation) ---------------
FROM worker-deps AS media-deps
# Opt-in Whisper CLI for video transcripts (the `whisper` group pulls torch).
# ffmpeg and its codecs live in this image only: its licence and codec
# notices are this image's.
ARG INSTALL_WHISPER=0
COPY docker/locked/whisper.txt /app/docker/locked/whisper.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && if [ "${INSTALL_WHISPER}" = "1" ]; then \
         pip install --no-cache-dir --require-hashes --no-deps -r /app/docker/locked/whisper.txt && pip check; \
       fi \
    && python /usr/local/share/motet/python_bytecode.py compile

# --- the Python SDK a Node base carries, for the Python 3.14 root ---------------
# A Node bundle's container runs its init (PID 1) and the developer loop's
# stand-in on Python: the Python 3.14 root, isolated, with this directory as its
# only path entry (motet_sdk.bundle_runtimes.NODE_BASE_PYTHON_PACKAGES). It
# holds the Python SDK and its dependencies (pydantic, PyYAML and theirs), with
# the versions and hashes docker/locked/base.txt gives them; pip check holds
# the set to what the SDK asks for. Only the SDK's package files enter, so its
# docs and examples do not change the image. Its bytecode is unchecked-hash,
# compiled in place by this 3.14, and bundle-base-node-26 checks it. A Python
# bundle uses none of it: it carries its own SDK on bundle-base-py314.
FROM ${BUNDLE_PYTHON314_IMAGE} AS sdk-python-314
COPY docker/locked/base.txt /tmp/locked/base.txt
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /tmp/python_bytecode.py
COPY motet-sdk/pyproject.toml motet-sdk/README.md /tmp/motet-sdk/
COPY motet-sdk/src /tmp/motet-sdk/src
RUN awk -v want=" annotated-types pydantic pydantic-core pyyaml typing-extensions typing-inspection " \
        '/^#/ { next } /^[a-z]/ { split($1, n, "=="); keep = index(want, " " n[1] " ") > 0 } keep' \
        /tmp/locked/base.txt > /tmp/sdk-requirements.txt \
    && python3 -m venv --without-pip /tmp/sdk-env \
    && pip --python /tmp/sdk-env/bin/python install --no-cache-dir --disable-pip-version-check \
        --require-hashes --no-deps -r /tmp/sdk-requirements.txt \
    && pip --python /tmp/sdk-env/bin/python install --no-cache-dir --disable-pip-version-check \
        --no-deps /tmp/motet-sdk \
    && pip --python /tmp/sdk-env/bin/python check --disable-pip-version-check \
    && mkdir -p /opt/motet \
    && mv /tmp/sdk-env/lib/python3.14/site-packages /opt/motet/sdk-python \
    && python3 /tmp/python_bytecode.py compile --only-trees /opt/motet/sdk-python \
    && rm -rf /tmp/sdk-env /tmp/motet-sdk /tmp/locked /tmp/sdk-requirements.txt /tmp/python_bytecode.py

# --- the TypeScript SDK, packed by Node 26 as a bundle installs it -------------
# dist/*.js (types stripped: Node strips none under node_modules), src/*.ts and
# a package.json whose exports point at dist (motet-sdk/typescript/scripts/pack.mjs).
FROM node-26 AS sdk-typescript-26
COPY motet-sdk/typescript/package.json motet-sdk/typescript/README.md /tmp/sdk-typescript/
COPY motet-sdk/typescript/src /tmp/sdk-typescript/src
COPY motet-sdk/typescript/scripts/pack.mjs /tmp/sdk-typescript/scripts/pack.mjs
RUN node --disable-warning=ExperimentalWarning /tmp/sdk-typescript/scripts/pack.mjs /tmp/sdk-typescript/build \
    && mkdir -p /opt/motet \
    && mv /tmp/sdk-typescript/build/package /opt/motet/sdk-typescript \
    && rm -rf /tmp/sdk-typescript

# --- bundle base for Python 3.14: the interpreter and nothing else ------------
# What a `runtime: python3.14` bundle's image builds on. The Python 3.14 root on
# the guest's distribution, with the certificates, time zones and service names
# the official Python image also installs. No pip, no packages and no SDK: a
# bundle's image brings everything it imports, its SDK included
# (motet_sdk/bundle_build/bundle.Dockerfile).
FROM ${BUNDLE_OS_IMAGE} AS bundle-base-py314
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates netbase tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=python-314-root /opt/python/3.14 /opt/python/3.14
ENV PATH=/opt/python/3.14/bin:${PATH} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN python3 -c "import ssl, sqlite3, venv, zoneinfo, sys; zoneinfo.ZoneInfo('America/New_York'); assert sys.prefix == '/opt/python/3.14', sys.prefix" \
    && test -z "$(ls /opt/python/3.14/lib/python3.14/site-packages | grep -v '^README.txt$')"

# --- bundle base for Node 26: what a `runtime: node26` bundle's image builds on --
# The platform's Node 26 with its npm at /opt/node/26 (the only Node on the
# PATH) and this release's packed @motet/sdk, which the Node recipe installs
# into each bundle's packages (motet_sdk/bundle_build/bundle-node.Dockerfile),
# on the guest's distribution, with the libatomic Node 26 loads. Beside them the
# Python 3.14 root and the Python SDK at /opt/motet/sdk-python, which the
# container's init, the developer loop's stand-in and the base identity run on;
# the first step fails the build when either lacks bytecode matching its
# sources or importing the SDK's host, init or stand-in compiles anything.
# Only the SDKs' package files enter, so their tests and spike do not change
# the image. Another Node major is another such target with its own pin.
FROM ${BUNDLE_OS_IMAGE} AS bundle-base-node-26
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates netbase tzdata libatomic1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=python-314-root /opt/python/3.14 /opt/python/3.14
COPY --from=sdk-python-314 /opt/motet/sdk-python /opt/motet/sdk-python
COPY --from=node-26 /usr/local/bin/node /opt/node/26/bin/node
COPY --from=node-26 /usr/local/lib/node_modules/npm /opt/node/26/lib/node_modules/npm
COPY --from=sdk-typescript-26 /opt/motet/sdk-typescript /opt/motet/sdk-typescript
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /opt/node/26/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /opt/node/26/bin/npx
ENV PATH=/opt/node/26/bin:/opt/python/3.14/bin:${PATH}
RUN --mount=type=bind,source=motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py,target=/tmp/motet-bytecode/python_bytecode.py \
    python3 /tmp/motet-bytecode/python_bytecode.py check --tree /opt/motet/sdk-python \
        --sys-path /opt/motet/sdk-python motet_sdk.process.host motet_sdk.process.init motet_sdk.local_runtime \
    && node --version \
    && npm --version \
    && node --input-type=module -e "const s = await import('/opt/motet/sdk-typescript/dist/strip.js'); if (typeof s.stripTree !== 'function') process.exit(1)" \
    && python3 -I -S -c "import sys; sys.path.insert(0, '/opt/motet/sdk-python'); import motet_sdk.process.host, motet_sdk.process.init, motet_sdk.local_runtime; assert sys.prefix == '/opt/python/3.14', sys.prefix; assert motet_sdk.__file__.startswith('/opt/motet/sdk-python/'), motet_sdk.__file__" \
    && test -z "$(ls /opt/python/3.14/lib/python3.14/site-packages | grep -v '^README.txt$')"

# ============================ runtime targets ================================

# Motet's files, gathered once and copied into each runtime target. app-base is
# what the slim worker needs, the docs core.docs_read serves included (every
# Firecracker role's image carries the same /app: the host's code tree is cut
# from it); app adds the docker/ and scripts/ trees (the platform worker builds
# images from them).
FROM scratch AS app-base
COPY motet /app/motet
COPY motet-sdk /app/motet-sdk
COPY config /app/config
COPY pyproject.toml /app/
COPY docs/developer_onboarding /app/docs/developer_onboarding

FROM app-base AS app
COPY docker /app/docker
COPY scripts /app/scripts

# worker-base: the slim worker (and the Firecracker bundle seat's runtime). The
# boot check (seat preload, stack warm-up, a bundle load, offline) fails this
# build if a module starts importing a package outside the `base` group.
FROM ${WORKER_BASE_DEPS_IMAGE} AS worker-base
# The platform's interpreters for a bundle's process on a Firecracker bundle
# seat: the Node 26 binary and the Python 3.14 root (the bake takes /opt/node
# and /opt/python into the bundle role's rootfs).
COPY --from=node-26 /usr/local/bin/node /opt/node/26/bin/node
COPY --from=python-314-root /opt/python/3.14 /opt/python/3.14
# Node 26 loads libatomic, which the Python base image does not carry (the
# guest installs its distribution's libatomic1).
RUN --mount=type=bind,from=node-26,source=/usr/lib,target=/mnt/node-lib \
    cp -P /mnt/node-lib/*-linux-gnu/libatomic.so.1* "/usr/lib/$(uname -m)-linux-gnu/" \
    && ldconfig \
    && /opt/node/26/bin/node --version \
    && env -i /opt/python/3.14/bin/python3 -c "import ssl, sqlite3, venv" \
    && mkdir -p /etc/motet && echo worker-base > /etc/motet/image-target
COPY --from=app-base /app /app
# The runtime's own SDK. A bundle process never imports it: it runs the SDK in
# its own packages on /opt/python or /opt/node.
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python -m motet.core.workers.components check \
    && python -m motet.core.workers.boot_check \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet \
        motet.core.workers.taskiq_app motet.core.workers.boot_check motet.core.seat.entry
CMD ["taskiq", "worker", "motet.core.workers.taskiq_app:broker", "--workers", "1", "--max-async-tasks", "4", "--log-level", "INFO"]

# platform: the platform worker (seat lifecycle, deploys, hosted bundle builds).
FROM ${PLATFORM_DEPS_IMAGE} AS platform
RUN mkdir -p /etc/motet && echo platform > /etc/motet/image-target
COPY --from=app /app /app
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python -m motet.core.workers.components check \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet \
        motet.core.workers.taskiq_app motet.core.workers.platform_lanes motet.core.seat.entry
CMD ["taskiq", "worker", "motet.core.workers.taskiq_app:broker", "--workers", "1", "--max-async-tasks", "192", "--receiver", "motet.core.workers.platform_lanes:LaneReceiver", "--log-level", "INFO"]

# media and worker share one runtime shape: the app and the entrypoint
# (Playwright Chromium in the mounted volume).

# media: a tenant's media seat (the core.media component).
FROM ${MEDIA_DEPS_IMAGE} AS media
RUN mkdir -p /etc/motet && echo media > /etc/motet/image-target
COPY --from=app /app /app
# The media smoke check converts a generated video through the media commands'
# own ffmpeg functions (offline), so an image that cannot fails here.
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python -m motet.core.workers.components check \
    && python -m motet.core.media.smoke \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet \
        motet.core.workers.taskiq_app motet.core.media.smoke motet.core.seat.entry
COPY docker/images/worker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
CMD ["taskiq", "worker", "motet.core.workers.taskiq_app:broker", "--workers", "1", "--max-async-tasks", "1000", "--log-level", "INFO"]

# worker: the standard worker. Last, so a build without --target gets it.
FROM ${WORKER_DEPS_IMAGE} AS worker
RUN mkdir -p /etc/motet && echo worker > /etc/motet/image-target
COPY --from=app /app /app
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python -m motet.core.workers.components check \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet \
        motet.core.workers.taskiq_app motet.core.seat.entry
COPY docker/images/worker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
CMD ["taskiq", "worker", "motet.core.workers.taskiq_app:broker", "--workers", "1", "--max-async-tasks", "1000", "--log-level", "INFO"]
