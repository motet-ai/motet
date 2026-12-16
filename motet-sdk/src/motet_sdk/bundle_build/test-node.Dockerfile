# Motet SDK - A Node bundle's image with its dev dependencies, for its tests
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Apache License, Version 2.0.
#
# What `motet bundle test` runs a `runtime: node26` bundle's own tests in,
# and what `motet bundle check` runs its tsc step in: the bundle's image
# (built as publish builds it) plus its lockfile installed again with dev
# dependencies into /bundle/node_modules (install_bundle_node_dev.mjs), with
# the SDK frozen into the image as node_modules/@motet/sdk. The bundle's files
# are mounted at /bundle/<id>, so Node and npm find these packages by walking
# up. Never pushed, never in a seat.

ARG BUNDLE_IMAGE

FROM ${BUNDLE_IMAGE}
COPY package.json package-lock.json install_bundle_node_dev.mjs /work/
ENV NPM_CONFIG_IGNORE_SCRIPTS=true NPM_CONFIG_FUND=false NPM_CONFIG_AUDIT=false NPM_CONFIG_UPDATE_NOTIFIER=false
RUN node /work/install_bundle_node_dev.mjs --work /work --prefix /bundle --sdk /opt/motet/sdk-typescript \
    && rm -rf /work /root/.npm
ENV NODE_ENV=test
