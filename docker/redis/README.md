# Redis TLS

Local Compose runs one Valkey of its own, `redis`: the platform's (seat
placement, platform lanes, locators, the blank pool, the map of tenant
Valkeys). Services reach it through the stunnel proxy `redis-tls`
(`rediss://redis-tls:6380`, `MOTET_REDIS_URL`), which loads `tls/redis.crt`
and `tls/redis.key` and looks up the Valkey on each connection, so it follows
a restarted Valkey container to its new address.

Each tenant's keys live in that tenant's own Valkey, a seat the platform's
Docker backend starts (`motet-seat-valkey_*`, from `MOTET_VALKEY_IMAGE`, its
AOF on a named volume) when the tenant is provisioned. The backend names each
one to the `valkey-gateway` through the `tenant_valkey_handoff` volume; every
service reaches a tenant's Valkey through the gateway, never directly.

`tls/` is gitignored. A clean clone does not include those files.

## What creates the certificates

- `motet local up` and `motet local recreate` write `tls/` when it is
  missing. They prefer `docker/redis/generate-tls-certs.sh`, and fall back to
  host `openssl`.
- The `redis-tls` image entrypoint generates ephemeral certificates inside the
  container when the mounted `tls/` volume has no server pair. Application
  services use `ssl_cert_reqs=none`, so they do not need the host `tls/` CA.

## Generate certificates yourself

```bash
./docker/redis/generate-tls-certs.sh
```

This script creates:

- `tls/ca.crt` / `tls/ca.key` — Certificate Authority
- `tls/redis.crt` / `tls/redis.key` — Redis server certificate
- `tls/client.crt` / `tls/client.key` — client certificate (optional mutual TLS)

Validity is 365 days. Private keys are mode `600`.

## Sign-in failures

SSO stores OAuth state in Redis through `redis-tls`. If the proxy is
crash-looping, Sign in with SSO returns `Name or service not known` for
`redis-tls:6380`. Recreate the stack after `tls/` exists:

```bash
motet local down
motet local up --build
```
