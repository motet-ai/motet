# Secure your stack

For a stack you run yourself: TLS, the network around it, the vault's settings, what the runtime logs about sign-in, and a checklist before production. On the hosted service Motet does these.

## Transport Security (TLS)

### Redis TLS

TLS is enabled by the **URL scheme**, not a separate flag. Use `rediss://`
and Motet applies SSL parameters to the connection pool; with plain
`redis://` the SSL settings below are ignored entirely.

```bash
# Enable Redis TLS by using the rediss:// scheme
export MOTET_REDIS_URL=rediss://redis.example.com:6380/0

# Optional: CA bundle for verifying the server certificate
export MOTET_REDIS_CA_CERT=/path/to/ca.pem

# Certificate validation: NONE | OPTIONAL | REQUIRED
export MOTET_REDIS_SSL_CERT_REQS=REQUIRED
```

Setting `MOTET_REDIS_SSL_CERT_REQS=NONE` also disables hostname checking, which
is intended for self-signed certificates in development — never production.

### HTTP API TLS

Always use HTTPS in production:

```bash
# ✅ CORRECT: HTTPS
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" https://motet.example.com/api/v1/chat

# ❌ WRONG: HTTP (unencrypted)
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" http://motet.example.com/api/v1/chat
```

**Reverse Proxy Configuration** (nginx):

```nginx
server {
    listen 443 ssl http2;
    server_name motet.example.com;
    
    # TLS certificates
    ssl_certificate /etc/ssl/certs/motet.crt;
    ssl_certificate_key /etc/ssl/private/motet.key;
    
    # Strong TLS configuration
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers 'ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256';
    ssl_prefer_server_ciphers off;
    
    # HSTS header
    add_header Strict-Transport-Security "max-age=31536000" always;
    
    location / {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### mTLS (Mutual TLS)

Motet has **no built-in mTLS layer** and reads no mTLS environment variables.
Terminate mutual TLS at the infrastructure boundary instead:

- **HTTP API**: require client certificates at the reverse proxy (nginx
  `ssl_client_certificate` + `ssl_verify_client on`) or your load balancer.
- **Redis**: use a `rediss://` URL with a managed Redis that enforces client
  certificates, as shown under [Redis TLS](#redis-tls).
- **Service mesh**: let the mesh (Istio, Linkerd) handle peer authentication.

Motet authenticates callers with JWT bearer tokens; mTLS is a transport
control layered underneath, not a replacement for it.

## Network Security

### Firewall Rules

Restrict network access to Motet services:

```bash
# Allow only necessary ports
iptables -A INPUT -p tcp --dport 8000 -j ACCEPT  # HTTP API
iptables -A INPUT -p tcp --dport 6379 -j DROP    # Block external Redis
iptables -A INPUT -p tcp --dport 5672 -j DROP    # Block external RabbitMQ

# Allow internal network only
iptables -A INPUT -s 10.0.0.0/8 -p tcp --dport 6379 -j ACCEPT
```

### VPC/Network Isolation

Deploy Motet in isolated network:

```yaml
# AWS VPC example
VPC:
  CIDR: 10.0.0.0/16
  
  PublicSubnet:
    - CIDR: 10.0.1.0/24
      Resources: [LoadBalancer, BastionHost]
  
  PrivateSubnet:
    - CIDR: 10.0.10.0/24
      Resources: [Workers, Redis]
  
  SecurityGroups:
    LoadBalancer:
      Ingress: [443/tcp from 0.0.0.0/0]
      Egress: [8000/tcp to Workers]
    
    Workers:
      Ingress: [8000/tcp from LoadBalancer]
      Egress: [6379/tcp to Redis, 5672/tcp to RabbitMQ]
    
    Redis:
      Ingress: [6379/tcp from Workers only]
      Egress: [none]
```

### Service Mesh

For advanced deployments, use service mesh:

```yaml
# Istio example
apiVersion: security.istio.io/v1beta1
kind: PeerAuthentication
metadata:
  name: motet-mtls
spec:
  mtls:
    mode: STRICT  # Require mTLS for all traffic

---
apiVersion: security.istio.io/v1beta1
kind: AuthorizationPolicy
metadata:
  name: motet-authz
spec:
  rules:
  - from:
    - source:
        principals: ["cluster.local/ns/motet/sa/worker"]
    to:
    - operation:
        methods: ["POST"]
        paths: ["/api/v1/*"]
```

## Vault Configuration

The vault has a single backend — Motet's own encrypted store — and there is no
pluggable backend selector for AWS Secrets Manager, HashiCorp Vault, or Google
Secret Manager. It is configured with:

```bash
export MOTET_VAULT_ENABLED=true
export MOTET_VAULT_MASTER_KEY=$(openssl rand -hex 32)   # required; make it once and keep it
export MOTET_VAULT_SALT=<salt>
export MOTET_VAULT_TIMEOUT_SECONDS=10
```

Motet refuses to start the vault service without `MOTET_VAULT_MASTER_KEY`
rather than generating one, so that credentials never become unreadable after
a restart. Make the key with a random generator, keep a copy where you keep
your other recovery secrets, and do not change it once the stack holds
credentials: nothing sealed under the old key opens under a new one. To source that key from an external secret manager, inject it as an
environment variable at deploy time.

## Environment Variable Security

**Never** commit secrets to code:

```python
# ✅ CORRECT: Use environment variables or the vault
api_key = os.getenv("WEATHER_API_KEY")
# OR, inside a command, via the context helper
api_key = motet.vault.get_api_key("weather")

# ❌ WRONG: Hardcoded secret
api_key = "sk-secret-xyz"  # NEVER DO THIS!
```

**Use secret scanning**:

```bash
# Pre-commit hook to detect secrets
pip install detect-secrets
detect-secrets scan --baseline .secrets.baseline
```

## Security Monitoring

### What the runtime already logs

Authentication failures are logged for you, with the fields you need to chase
them, so this is not something you have to add:

```
Authentication failed     auth_type=jwt client_ip=… token_fingerprint=… reason=jwt_verification_failed
Authentication throttled  auth_type=jwt client_ip=… token_fingerprint=… reason=…
```

The token is recorded as a truncated SHA-256 fingerprint rather than the token
itself, which is what lets you correlate repeated attempts without putting
credentials in your logs. `reason` distinguishes a bad signature from an expired
token from a malformed header.

For your own security-relevant events, use structured logging with the same
identifiers so they join up with the above:

```python
import structlog

logger = structlog.get_logger(__name__)

logger.warning(
    "authorization_denied",
    principal_id=principal_id,
    tenant_id=tenant_id,
    resource=resource_id,
    action=action,
)
```

### Metrics

**Authentication is the only part of this page with metrics.** Two exist, both
on the `motet_` prefix:

| Metric | Labels | Notes |
|--------|--------|-------|
| `motet_auth_attempts_total` | `auth_type`, `status` | `auth_type` is `jwt`, `service_account`, `header`, `none` or `error`; `status` is `success` or `failure` |
| `motet_auth_latency_seconds` | `auth_type` | Histogram of verification time |

There are **no vault, encryption, or authorization metrics**. Access to a
credential and a failed role check are visible in logs but are not counted, so
alerting on them means log-based alerting rather than Prometheus.

A failed-authentication alert against the metric that exists:

```yaml
groups:
- name: security
  rules:
  - alert: HighFailedAuthRate
    expr: rate(motet_auth_attempts_total{status="failure"}[5m]) > 10
    annotations:
      summary: "High failed authentication rate"
      description: "{{ $value }} failed auth/sec over 5 minutes"

  - alert: HeaderAuthInProduction
    expr: increase(motet_auth_attempts_total{auth_type="header"}[5m]) > 0
    annotations:
      summary: "Insecure header authentication used"
      description: "Header auth should not succeed in production"
```

The second one is worth having: header auth succeeding in production means
`MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS` is on somewhere it should not be, and
the metric will show it even if the startup guard was bypassed with the non-dev
override.

## Security Configuration Checklist

### Production Checklist

**Authentication & Authorization**:

- [ ] JWT authentication enabled (`MOTET_JWT_JWKS_URL`)
- [ ] `MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=false`, and
      `..._IN_NON_DEV` **not** set
- [ ] JWT issuer and audience validated (`MOTET_JWT_ISSUER`, `MOTET_JWT_AUDIENCE`)
- [ ] `MOTET_JWT_ALG_ALLOWLIST` restricted to the algorithms you actually issue
- [ ] `MOTET_TENANT_ENFORCE_MEMORY_FILTER=true` on any multi-tenant deployment
- [ ] Service accounts used for automation, with least-privilege roles
- [ ] Static `X-API-Key` unset unless something genuinely needs it

> Tenant isolation comes from the verified principal and key namespacing;
> there is no mode switch that turns it on or off.

**Seats and the Valkey gateway** (a deployed stack sets all of these; check
them on a stack assembled by hand):

- [ ] `MOTET_VALKEY_GATEWAY_MODE=enforce` on every Firecracker host, and the
      seat gateway on (`MOTET_SEAT_REDIS_GATEWAY` not `0`)
- [ ] `MOTET_FC_EGRESS_POLICY=enforce` on every Firecracker host
- [ ] `MOTET_USER_GRANT_MODE=enforce` as the platform default
- [ ] Tenant workers run as seats, not as plain Compose containers, for every
      tenant you do not trust with the others' process

**Encryption at Rest**:

- [ ] `MOTET_VAULT_MASTER_KEY` supplied and secured
- [ ] `MOTET_ALLOW_EPHEMERAL_MASTER_KEY` **not** set in production
- [ ] Tenant keys resolvable for every tenant you serve
- [ ] Rotation plan owned by you: `motet tenants rotate-key` replaces a
      tenant's key ([Key Rotation](./isolation-and-encryption.md#key-rotation)),
      and nothing schedules it

> The vault refuses to auto-generate a master key: without
> `MOTET_VAULT_MASTER_KEY` it raises unless `MOTET_ALLOW_EPHEMERAL_MASTER_KEY=true`.
> An ephemeral key is lost on restart, which means every credential encrypted
> under it becomes unreadable — fine for a test run, silent data loss in
> production.

**Transport Security**:

- [ ] HTTPS enforced (reverse proxy with TLS)
- [ ] Redis TLS enabled
- [ ] Certificate validation enabled
- [ ] Strong TLS protocols only (TLS 1.2+)
- [ ] HSTS header configured

**Network Security**:

- [ ] Firewall rules configured
- [ ] VPC/network isolation enabled
- [ ] Redis not publicly accessible
- [ ] Internal services on private network

**Secrets Management**:

- [ ] Vault master key secured
- [ ] Environment variables protected
- [ ] No hardcoded secrets in code
- [ ] Secret scanning enabled (pre-commit hooks)

**Monitoring & Tool Restrictions**:

- [ ] `MOTET_HTTP_TOOL_ALLOW_DOMAINS` / `..._DENY_DOMAINS` configured
- [ ] Alerting on `motet_auth_attempts_total{status="failure"}`
- [ ] Alerting on `motet_auth_attempts_total{auth_type="header"}` — should be zero
      in production
- [ ] Log aggregation captures `Authentication failed` / `Authentication
      throttled` events, since vault and authorization have no metrics

### Development Checklist

- [ ] Headers allowed for local development
- [ ] Test service accounts created
- [ ] Local Keycloak configured (optional)
- [ ] Security testing performed
- [ ] Input validation tested
- [ ] Authorization checks verified
