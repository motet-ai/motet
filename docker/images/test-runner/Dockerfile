# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

# The Valkey gateway's and the seats' RESP framing (motet-resp, C), compiled into a wheel on
# the same PYTHON_IMAGE; the deps stage installs only the wheel.
FROM ${PYTHON_IMAGE} AS motet-resp-wheel
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY docker/locked/resp-build.txt /tmp/resp-build.txt
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/resp-build.txt
COPY motet-resp /src/motet-resp
RUN pip wheel --no-cache-dir --no-deps --no-build-isolation --wheel-dir /wheels /src/motet-resp

FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

COPY docker/locked/test.txt /app/docker/locked/test.txt
COPY docker/images/test-runner/install_deps.sh /tmp/install_deps.sh
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,from=motet-resp-wheel,source=/wheels,target=/tmp/motet-resp-wheels \
    bash /tmp/install_deps.sh && rm /tmp/install_deps.sh \
    && pip install --no-cache-dir --no-deps /tmp/motet-resp-wheels/*.whl && pip check \
    && python /usr/local/share/motet/python_bytecode.py compile

COPY motet /app/motet
COPY config /app/config
COPY docker /app/docker
COPY external /app/external
COPY scripts /app/scripts
COPY tests /app/tests
COPY docs/developer_onboarding /app/docs/developer_onboarding
COPY pyproject.toml /app/
COPY docker/images/test-runner/configure_runtime.sh /tmp/configure_runtime.sh
RUN --mount=type=cache,target=/root/.cache/pip bash /tmp/configure_runtime.sh && rm /tmp/configure_runtime.sh \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet pytest

CMD ["python", "-m", "pytest", "tests/", "-v", "--tb=short"]

