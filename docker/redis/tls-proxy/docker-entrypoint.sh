#!/bin/sh
# Motet redis-tls proxy entrypoint.
# stunnel needs a server certificate. A clean clone (and motet-eval) has no
# tls/ material because those files are gitignored, so generate ephemeral
# certs when the mounted volume is empty, with stunnel.conf pointed at them.

set -e

CERT_DIR="/tls"
CONF_SOURCE="/etc/stunnel/stunnel.conf"
CONF="${CONF_SOURCE}"

if [ ! -f "${CERT_DIR}/redis.crt" ] || [ ! -f "${CERT_DIR}/redis.key" ]; then
  CERT_DIR="/tmp/motet-tls"
  mkdir -p "${CERT_DIR}"
  echo "tls/ has no Redis server certificate; generating ephemeral material for local evaluation"
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "${CERT_DIR}/redis.key" \
    -out "${CERT_DIR}/redis.crt" \
    -days 365 \
    -subj "/CN=redis-tls/O=Motet/C=US"
  cp "${CERT_DIR}/redis.crt" "${CERT_DIR}/ca.crt"
  CONF="${CERT_DIR}/stunnel.conf"
  sed "s#/tls/#${CERT_DIR}/#" "${CONF_SOURCE}" > "${CONF}"
fi

exec stunnel "${CONF}"
