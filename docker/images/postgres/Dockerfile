# Postgres for an ovh host: the PG 15 image plus pgvector (the ``vector``
# type of the change log's vectors, from the PGDG repository the image
# already uses) and WAL-G, which archives
# WAL and base backups to S3 (hosting/deployer/backup_pg.py). WAL-G is pinned
# to a release and checked against its published SHA-256. The base stays on
# Debian bookworm: a new glibc changes text collation under existing data.
ARG PG_IMAGE=postgres:15-bookworm
FROM ${PG_IMAGE}

ARG WALG_VERSION=v3.0.9
ARG WALG_ASSET=wal-g-pg-22.04-amd64.tar.gz
ARG WALG_SHA256=4f03ee4679db7f660bfd1b2b8291ac5df247cd2ec48074b60c112f4897299f24

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl "postgresql-${PG_MAJOR}-pgvector"; \
    curl -fsSL -o /tmp/walg.tar.gz "https://github.com/wal-g/wal-g/releases/download/${WALG_VERSION}/${WALG_ASSET}"; \
    echo "${WALG_SHA256}  /tmp/walg.tar.gz" | sha256sum -c -; \
    mkdir /tmp/walg; \
    tar -xzf /tmp/walg.tar.gz -C /tmp/walg; \
    install -m 0755 "$(find /tmp/walg -type f -name 'wal-g*' | head -n 1)" /usr/local/bin/wal-g; \
    rm -rf /tmp/walg /tmp/walg.tar.gz /var/lib/apt/lists/*; \
    wal-g --version
