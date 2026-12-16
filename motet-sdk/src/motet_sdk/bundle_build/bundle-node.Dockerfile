# Motet SDK - A Node bundle's image: bundle-base-node plus the bundle's packages
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Apache License, Version 2.0.
#
# The recipe for a Node runtime's bundle image (`runtime: node26`). The platform builds it at
# publish (motet.core.bundles.bundle_image_build) over a scratch context
# holding only the bundle's package.json, its package-lock.json and
# build_bundle_node_env.mjs (beside this file). No bundle code enters the
# build; the code arrives with the package when a seat wakes.
#
# BUNDLE_BASE_IMAGE is the runtime's bundle-base-node: the platform's Node for
# that major at /opt/node/<major> (the only Node on its PATH) and this
# release's packed @motet/sdk at /opt/motet/sdk-typescript (for node26 the
# bundle-base-node-26 target of docker/images/worker/Dockerfile in the Motet
# repository, published as <registry>/bundle-base-node:26-<tag>). The bundle
# stage refuses a base whose Node is not BUNDLE_RUNTIME's major.
#
# The resolve stage installs the bundle's lockfile with `npm ci --omit=dev
# --ignore-scripts` into /opt/bundle, puts the release's SDK in as
# node_modules/@motet/sdk (frozen with the image), and writes the CycloneDX
# SBOM and summary.json in /opt/bundle.meta. The platform audits the packages
# with OSV after the build. The import of the SDK's host proves the packages
# hold what the bundle process needs (the SDK and its peer, zod).
#
# Build with --provenance=false: an attestation records build-time detail and
# would give identical content a new digest, so a new pin.

ARG BUNDLE_BASE_IMAGE

FROM ${BUNDLE_BASE_IMAGE} AS bundle-resolve
WORKDIR /work
COPY package.json package-lock.json build_bundle_node_env.mjs /work/
ENV NPM_CONFIG_IGNORE_SCRIPTS=true NPM_CONFIG_FUND=false NPM_CONFIG_AUDIT=false NPM_CONFIG_UPDATE_NOTIFIER=false
RUN node /work/build_bundle_node_env.mjs --work /work --prefix /opt/bundle --meta /opt/bundle.meta \
        --sdk /opt/motet/sdk-typescript

FROM ${BUNDLE_BASE_IMAGE} AS bundle
ARG BUNDLE_ID
ARG BUNDLE_RUNTIME=node26
COPY --from=bundle-resolve /opt/bundle /opt/bundle
COPY --from=bundle-resolve /opt/bundle.meta /opt/bundle.meta
ENV MOTET_WORKER_BUNDLE_ID=${BUNDLE_ID} NODE_ENV=production
LABEL dev.motet.bundle.id="${BUNDLE_ID}" dev.motet.bundle.runtime="${BUNDLE_RUNTIME}"
RUN test "node$(node -p 'process.versions.node.split(".")[0]')" = "${BUNDLE_RUNTIME}" \
        || { echo "the base image's Node is $(node --version), not ${BUNDLE_RUNTIME}'s" >&2; exit 1; } \
    && node --input-type=module -e "await import('/opt/bundle/node_modules/@motet/sdk/dist/host.js')"
