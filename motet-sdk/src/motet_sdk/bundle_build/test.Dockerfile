# Motet SDK - A Python bundle's image with its test runner
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Apache License, Version 2.0.
#
# What `motet bundle test` runs the bundle's own tests in: the bundle's
# image (built as publish builds it) plus the locked test runner
# (bundle-test.txt, hash-pinned) and the bundle's tests/requirements.txt when
# it has one, in /opt/bundle-test. The path is /opt/bundle then
# /opt/bundle-test, so the bundle's own packages win and the tests import
# what a seat imports. The image's interpreter has no pip: a throwaway stage
# installs with the pip its standard library bundles. Never pushed, never in a seat.

ARG BUNDLE_IMAGE

FROM ${BUNDLE_IMAGE} AS bundle-test-install
COPY bundle-test.txt test-requirements.txt /tmp/bundle-test/
RUN python3 -m venv /opt/test-tools \
    && /opt/test-tools/bin/pip install --no-cache-dir --disable-pip-version-check --require-hashes --no-deps \
        --target /opt/bundle-test -r /tmp/bundle-test/bundle-test.txt \
    && if [ -s /tmp/bundle-test/test-requirements.txt ]; then \
        /opt/test-tools/bin/pip install --no-cache-dir --disable-pip-version-check --target /opt/bundle-test \
            -r /tmp/bundle-test/test-requirements.txt; fi

FROM ${BUNDLE_IMAGE}
COPY --from=bundle-test-install /opt/bundle-test /opt/bundle-test
ENV PYTHONPATH=/opt/bundle:/opt/bundle-test
RUN python3 -c "import pytest, motet_sdk.testing; assert motet_sdk.__file__.startswith('/opt/bundle/')"
