# Motet seat-runtime: the runtime MCP server, workspace and Valkey seats start from.
# deps + thin runtime (Phase B). A base image: no service runs it as it is. A Docker
# MCP server seat mounts the runtime packed from it, and the Firecracker bake takes
# its guest layer from it.

ARG DEPS_IMAGE=deps
# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

# The tenant Valkey seat's RESP framing (motet-resp, C), compiled into a wheel on
# the same PYTHON_IMAGE; the deps stage installs only the wheel.
FROM ${PYTHON_IMAGE} AS motet-resp-wheel
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY docker/locked/resp-build.txt /tmp/resp-build.txt
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/resp-build.txt
COPY motet-resp /src/motet-resp
RUN pip wheel --no-cache-dir --no-deps --no-build-isolation --wheel-dir /wheels /src/motet-resp

FROM ${PYTHON_IMAGE} AS deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

COPY docker/locked/seat-runtime.txt /app/docker/locked/seat-runtime.txt
COPY docker/images/seat-runtime/install_deps.sh /tmp/install_deps.sh
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,from=motet-resp-wheel,source=/wheels,target=/tmp/motet-resp-wheels \
    bash /tmp/install_deps.sh && rm /tmp/install_deps.sh \
    && pip install --no-cache-dir --no-deps /tmp/motet-resp-wheels/*.whl && pip check \
    && python /usr/local/share/motet/python_bytecode.py compile

FROM ${DEPS_IMAGE} AS runtime

COPY motet /app/motet
COPY config /app/config
COPY pyproject.toml /app/
# The documentation is part of /app in every Firecracker role's image: the
# host's code tree is cut from it, and a worker seat's core.docs_read reads it.
COPY docs/developer_onboarding /app/docs/developer_onboarding
# The runtime imports motet_sdk (shared ids and policy); the SDK's own deps are in the lock.
COPY motet-sdk /app/motet-sdk
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet \
        motet.core.seat.entry motet.core.seat.mcp_server motet.core.seat.workspace motet.core.seat.valkey

# Nothing to serve: the image is a template and a source of the seat runtime.
CMD ["python", "-c", "print('seat-runtime is a base image: seats start from it, nothing runs it')"]
