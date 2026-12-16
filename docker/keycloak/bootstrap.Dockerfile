# The Python base image; --build-arg PYTHON_IMAGE=... builds on another.
ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE}

ARG KEYCLOAK_VERSION=26.8.2
ENV KC_HOME=/opt/keycloak

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl unzip ca-certificates openjdk-21-jre-headless \
    && curl -sSL https://github.com/keycloak/keycloak/releases/download/${KEYCLOAK_VERSION}/keycloak-${KEYCLOAK_VERSION}.zip -o /tmp/keycloak.zip \
    && unzip /tmp/keycloak.zip -d /opt \
    && mv /opt/keycloak-${KEYCLOAK_VERSION} ${KC_HOME} \
    && rm -rf /var/lib/apt/lists/* /tmp/keycloak.zip

WORKDIR /app
COPY docker/keycloak/bootstrap_orgs.py /app/bootstrap_orgs.py
# The script runs as __main__ (never cached); the standard library it imports is precompiled.
COPY motet-sdk/src/motet_sdk/bundle_build/python_bytecode.py /usr/local/share/motet/python_bytecode.py
RUN python /usr/local/share/motet/python_bytecode.py compile \
    && python /usr/local/share/motet/python_bytecode.py check argparse dataclasses json shlex subprocess

ENTRYPOINT ["python", "/app/bootstrap_orgs.py"]

