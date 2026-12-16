# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

COPY docker/locked/vault-init.txt /app/docker/locked/vault-init.txt
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
# Every locked package installs from a prebuilt wheel: no system packages or
# compiler. --only-binary makes a future dependency that needs one fail here.
RUN pip install --no-cache-dir --require-hashes --no-deps --only-binary :all: -r /app/docker/locked/vault-init.txt \
    && pip check \
    && python /usr/local/share/motet/python_bytecode.py compile

COPY motet /app/motet
COPY motet-sdk /app/motet-sdk
COPY config /app/config
COPY docker /app/docker
COPY external /app/external
COPY scripts /app/scripts
COPY pyproject.toml /app/
RUN pip install --no-cache-dir --no-deps -e /app/motet-sdk \
    && python /usr/local/share/motet/python_bytecode.py compile /app/motet /app/motet-sdk/src \
    && python /usr/local/share/motet/python_bytecode.py check --tree /app/motet --tree /app/motet-sdk/src motet.core.security.vault_service motet.core.security.system_principals

CMD ["bash", "-c", "python docker/vault/vault_init.py --env-file .env"]

