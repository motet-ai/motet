# Motet scheduler (Taskiq) — deps + thin runtime (Phase B).

ARG DEPS_IMAGE=deps
# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE} AS deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

COPY docker/locked/scheduler.txt /app/docker/locked/scheduler.txt
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
# Every locked package installs from a prebuilt wheel: no system packages or
# compiler. --only-binary makes a future dependency that needs one fail here.
RUN pip install --no-cache-dir --require-hashes --no-deps --only-binary :all: -r /app/docker/locked/scheduler.txt \
    && pip check \
    && python /usr/local/share/motet/python_bytecode.py compile

FROM ${DEPS_IMAGE} AS runtime

COPY motet /app/motet
COPY config /app/config
COPY docker /app/docker
COPY external /app/external
COPY scripts /app/scripts
COPY pyproject.toml /app/
# The runtime imports motet_sdk (shared ids and policy); the SDK's own deps are in the lock.
COPY motet-sdk /app/motet-sdk
RUN pip install --no-cache-dir --no-deps /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet motet.core.workers.taskiq_app taskiq.cli.scheduler.run

CMD ["taskiq", "scheduler", "motet.core.workers.taskiq_app:scheduler"]
