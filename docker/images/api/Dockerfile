# Motet API image — frontend + python deps + thin runtime (Phase B).
#
# Local / compose:
#   docker build -f docker/images/api/Dockerfile -t motet-api:latest .
#
# EC2 / shared deps:
#   docker build --target frontend-builder -t "$ECR/motet-api-frontend:$FHASH" ...
#   docker build --target deps -t "$ECR/motet-api-deps:$DHASH" ...
#   docker build \
#     --build-arg DEPS_IMAGE="$ECR/motet-api-deps:$DHASH" \
#     --build-arg FRONTEND_IMAGE="$ECR/motet-api-frontend:$FHASH" \
#     -t "$ECR/motet-api:latest" ...
#
# Note: COPY --from does not expand ARGs; alias the frontend via
# FROM ${FRONTEND_IMAGE} AS frontend-assets (BuildKit workaround).

ARG DEPS_IMAGE=deps
ARG FRONTEND_IMAGE=frontend-builder
# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

# Frontend assets are architecture-independent; build on the native platform so
# esbuild is not run under amd64 emulation on Apple Silicon.
FROM --platform=$BUILDPLATFORM node:20-slim AS frontend-builder
WORKDIR /build
COPY motet/interfaces/frontend /build/frontend
WORKDIR /build/frontend
RUN npm ci && npm run build

FROM ${PYTHON_IMAGE} AS deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

COPY docker/locked/api.txt /app/docker/locked/api.txt
COPY docker/images/api/install_deps.sh /tmp/install_deps.sh
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
RUN bash /tmp/install_deps.sh && rm /tmp/install_deps.sh \
    && python /usr/local/share/motet/python_bytecode.py compile

# Resolve frontend either from the local frontend-builder stage or a published
# motet-api-frontend:<hash> image (Phase B).
FROM ${FRONTEND_IMAGE} AS frontend-assets

FROM ${DEPS_IMAGE} AS runtime

# Copy built Vite apps so API can serve them at /chat/ and /manage/ (e.g. AWS).
# Local dev: volume .:/app overwrites this; use vite-dev and vite-admin instead.
COPY --from=frontend-assets /build/frontend/apps/chat-explorer/dist /app/static/chat
COPY --from=frontend-assets /build/frontend/apps/ops-dashboard/dist /app/static/manage

COPY motet /app/motet
COPY config /app/config
# The documentation Manage's Documentation page shows (/api/v1/developer-docs),
# and the screenshots its pages embed (/api/v1/developer-docs/images/<name>)
COPY docs/developer_onboarding /app/docs/developer_onboarding
COPY docs/images /app/docs/images
COPY docker /app/docker
COPY scripts /app/scripts
COPY pyproject.toml /app/
# The runtime imports motet_sdk (shared ids and policy); the SDK's own deps are in the lock.
COPY motet-sdk /app/motet-sdk
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet motet.server

EXPOSE 8000
CMD ["python", "-m", "motet.server", "--host", "0.0.0.0", "--port", "8000"]
