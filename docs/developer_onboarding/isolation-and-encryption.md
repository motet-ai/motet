# Isolation and encryption

How one organization's data and compute are kept from another's, and how what is stored is encrypted. [How organizations are kept apart](./how-organizations-are-kept-apart.md) is the short version; this page is the detail a security review or an operator needs.

## Data isolation is structural, not a convention

Isolation is not something you remember to do. Memory operations take **no
tenant argument at all**, so there is no parameter through which a command could
reach another tenant's data:

```python
# Scoping is implicit and unavoidable
motet.memory.store("You prefer email over phone calls", kind="preference")
# A fact of motet.principal_id in motet.project_id of motet.tenant_id,
# all of which came from the verified principal
```

Four layers hold that up:

1. **Identity comes from the token.** `tenant_id` is read from the authenticated
   `Principal` and carried on the command's distributed context. A `tenant_id`
   in a request body is never consulted, and the `X-Tenant-ID` header appears
   only in the CORS allowlist — nothing reads it as identity.
2. **The memory manager refuses ambiguity.** Every memory operation resolves
   identity from `MotetContext` and raises `ValueError` if `tenant_id`,
   `project_id`, or `principal_id` is empty, rather than falling back to a
   process-wide default. There is no override parameter to pass.
3. **Keys are physically namespaced.** Records live under `{tenant_id}:mem:…`,
   so a cross-tenant read would require a different key prefix. On managed Redis
   this is backed by RBAC globs (`~{tenant_id}:*`), enforcing separation at the
   datastore rather than only in application code.
4. **The Valkey gateway checks every key against the seat's tenant.** A seat
   reaches Valkey only through the gateway, authenticated by its seat id and
   lease, and the gateway's rule table says what each role may do to every key
   family. A worker seat is refused another tenant's keys, its own tenant's vault,
   auth and device registry families, and the platform's. In `enforce` mode the refused
   command is not forwarded; in `log` mode it is recorded and forwarded. See
   [Compute isolation: seats](#compute-isolation-seats) for which mode each stack
   runs.

So the failure mode worth guarding against is not a malicious tenant argument —
there is nowhere to put one. It is a command running with **no** identity
context, such as a background job constructed outside a request. That is why the
manager hard-fails instead of defaulting, and why
`MOTET_TENANT_ENFORCE_MEMORY_FILTER=true` is worth setting on any multi-tenant
deployment: it requires `tenant_id` to be present on memory operations and
raises when it is missing, instead of letting the operation land on default
context and read a different key prefix than it wrote. It defaults to `false`
and covers both the memory commands and the `/api/v1/memories` endpoints. The
drift it prevents is silent, so nothing will tell you it was needed.

## Compute isolation: seats

On a deployed stack a tenant's commands do not share a process with another
tenant's. They run in that tenant's **seats**: one Firecracker microVM running
one role (worker, MCP server, bundle, workspace) for one tenant,
started, hibernated and woken by the platform worker through the host agent.
What a seat holds and what it may reach:

- **Nothing before the wake.** The snapshot a seat wakes from holds no identity,
  secret, socket or tenant. Identity, endpoints and secrets arrive in the wake
  payload, and every socket is closed and every secret scrubbed before the seat
  is snapshotted again.
- **No database credential.** The host hands no database URL to a seat, the
  seat's egress opens no database port, and a seat that is handed one ignores
  it. Postgres is written by platform services only.
- **Valkey through the gateway, as itself.** A worker or bundle seat's
  Redis URL is the gateway on its own host, with the seat's id and lease as
  credentials; its egress allows the gateway's address instead of Valkey's. An
  MCP server seat reaches the gateway with a lease that opens its own stream
  link's streams and nothing else, and that the vault refuses. A workspace seat
  gets no Redis URL at all.
- **The vault through the API, under a lease.** In `lease` mode (the default) a
  seat reads credentials through `POST /api/v1/vault/resolve` with a lease the
  platform minted for it. The lease opens its own tenant's encryption key and
  nothing else: any other tenant's key, `platform` and `default-tenant`
  included, is 403. No seat carries a model provider key: a worker seat reads
  its organization's own key, or the platform's when the organization's
  provider policy allows it, over the same endpoint when it makes a model call;
  a bundle seat receives only the lease and is refused the platform-shared
  credentials and the organization's provider keys even as itself.
- **Egress by role.** A worker seat may reach its identity endpoints, DNS and the
  internet; an MCP server or workspace seat DNS and the internet only. The
  instance metadata service, the host agent and the private ranges are denied
  to every seat.
- **Released to zero.** A tenant with no running command for its idle TTL
  (`MOTET_TENANT_IDLE_TTL_SECONDS`, 30 minutes unless the tenant's domain sets
  its own) has its seats hibernated or terminated, its workers first and its MCP server
  seats after them. The
  next command for the tenant wakes them from the tenant's snapshot.
- **A bundle in its own seat and its own process.** A tenant's hosted bundle
  runs in a bundle seat, and the bundle's code only in a sandboxed process
  inside it (bubblewrap) with no lease, key or Valkey connection; the seat's
  runtime serves its upcalls and routes its model calls to the tenant's worker
  seats.

The modes are settings, and their defaults differ by how the stack was made:

| Setting | Values | Code default | Deployed stack |
|---|---|---|---|
| `MOTET_VALKEY_GATEWAY_MODE` | `off`, `log`, `enforce` | `log` | `enforce` |
| `MOTET_FC_EGRESS_POLICY` (host agent) | `off`, `log`, `enforce` | `log` | `enforce` |
| `MOTET_USER_GRANT_MODE` (user grants: a signed statement of which user a command is for, verified by the seat before it runs the command and by the vault before it resolves on that user's behalf; a tenant's domain may set its own) | `off`, `log`, `enforce` | `off` | `enforce` |

So: a deployed stack (EC2 with Firecracker seat hosts) enforces all three. The local Compose
stack runs its tenant workers as plain containers behind the gateway in `log`
mode, which is scoping, not enforcement; it does enforce user grants (Compose
sets `MOTET_USER_GRANT_MODE` to `enforce`, and each Docker seat is started
with its tenant's mode and the public keys). A stack you
assemble by hand has the code defaults until you set the modes. No setting
gives a seat the platform's vault master key: every seat reads the vault with a
lease of its own.

## Where the record lives

Isolation is only as good as what survives a restart, so it is worth knowing
which store is the record. **Postgres** is: vault rows, the tenant encryption
keys among them (`vault.credentials`); tenants, their compute domains and
service accounts; schedules; budgets; bundle registries; the spend and seat-time
rows; the command audit; and the change log that conversations, memory, vectors
and bundle state are rebuilt from. **Valkey** is the broker and the working set.
Catalog and vault writes go to Postgres first and are projected into Valkey at
the record's revision; conversation, memory and vector writes land in Valkey and
are appended to a change log the platform worker ingests into Postgres. Either
way a flushed Valkey is rebuilt from the record, losing at most the changes not
yet ingested. Memory items reach Postgres still sealed under the tenant key.
Only platform services (the API, the platform worker, vault-init) hold a
database login; a seat reads and writes its tenant's rows through the API with
its lease.

## Encryption at Rest

Motet encrypts sensitive data at rest, in Valkey and in the Postgres record, which holds the same ciphertext.

### Why Encryption Matters

**Without encryption**, Redis compromise exposes all data:

```bash
# Attacker gains Redis access
redis-cli GET "acme:cmd:data:abc123"
# Returns: {"api_key": "sk-secret-xyz", "user_data": {...}}
```

**With encryption**, data is protected even if Redis is compromised:

```bash
redis-cli GET "acme:cmd:data:abc123"
# Returns: {"encrypted": true, "encrypted_data": "...", "dek": {...}}
# Useless without tenant encryption key
```

### Encryption Architecture

Motet uses **envelope encryption** for maximum security:

1. **Data Encryption Key (DEK)**: Unique random key per command
2. **Key Encryption Key (KEK)**: Tenant-specific master key in vault
3. **DEK wraps data**: AES-256-GCM encrypts command data with DEK
4. **KEK wraps DEK**: Tenant KEK encrypts the DEK before storage

```python
# Automatic encryption - no code changes needed!
@motet.command()
def process_sensitive_data(data: MyData, motet: MotetContext):
    """Process data that is stored encrypted."""
    # Data automatically encrypted before Redis storage
    # Decrypted automatically when read
    return {"result": "success"}
```

### What Gets Encrypted

| Data Type | Encryption Status | Notes |
|-----------|------------------|-------|
| Vault credentials | ✅ Always encrypted (AES-256-GCM, bound to the credential's owner) | Highest security |
| Command data | ✅ Encrypted with envelope | Contains API keys, PII |
| Command results | ✅ Encrypted with envelope | May contain sensitive data |
| Memory items | ✅ Encrypted with envelope | User conversations, content |
| Schedule data | ✅ Encrypted with envelope | Scheduled command payloads |
| Command metadata | ⚠️ Plaintext | Non-sensitive: timestamps, IDs |

### Tenant Isolation Through Encryption

Each tenant has a separate encryption key:

```python
# Tenant A's data encrypted with Tenant A's key
tenant_a_key = vault.get_encryption_key("tenant-a")

# Tenant B CANNOT decrypt Tenant A's data
# Even if Tenant B compromises Redis
```

**Benefits**:

- ✅ One tenant's key does not open another tenant's data
- ✅ Cryptographic isolation (not just access control)

Every tenant's key is itself sealed under the platform's key. A tenant's key is rotated by a platform admin, and the keys it replaces are kept ([Key Rotation](#key-rotation)).

### Key Management

#### Automatic Key Generation

Encryption keys are automatically generated for new tenants:

```python
# First command for tenant creates key
result = motet.do(my_command, data=MyData(value="test"))
# Vault automatically generates tenant encryption key
# Key cached in memory for performance
```

#### Key Storage

Each tenant's key lives in the vault under `encryption:tenant:{tenant_id}`, as a
base64 `key` field holding 32 bytes for AES-256. The vault's record is Postgres
(`vault.credentials`, sealed under the master key); Valkey holds a read-through
copy that a write invalidates. `EncryptionService` caches the key in memory
for at most an hour (`MOTET_TENANT_KEY_CACHE_SECONDS`), and a mismatch in
length is rejected rather than truncated.

A seat never holds a tenant key it was not leased: its `/resolve` lease opens
its own tenant's key, and every other tenant's key is refused.

A person's device never holds a tenant key: it runs only leaf calls, over an
end-to-end encrypted link to the organization's device broker seat, which
holds the lease.

#### Key Rotation

A platform admin rotates a tenant's key with the API or the CLI:

```bash
motet tenants rotate-key acme --reason "yearly rotation"
motet tenants rotate-key acme --reason "suspected leak" --emergency
```

The route is `POST /api/v1/tenants/{tenant_id}/key/rotate` with a `reason` and
`emergency`. The organization's Audit record shows who rotated the key, when,
whether it was an emergency rotation, and the reason; a rotation whose Audit row
cannot be written does not run. A rotation is run by a platform
admin: nothing schedules one. A rotation writes a new key as `encryption:tenant:{tid}` and keeps
the one it replaces as `encryption:tenant:{tid}:v{n}`. Each wrapped record key
names the fingerprint of the key that wrapped it, and decryption opens it with
that version, so data written before a rotation stays readable.

- **A routine rotation** takes nothing offline. New record keys are wrapped
  under the new key from each process's next read of it: at once on the API and
  the platform workers, within `MOTET_TENANT_KEY_CACHE_SECONDS` (an hour) on a
  seat. Search keys and workspace certificate authorities stay where they are.
- **An emergency rotation** also moves search and workspaces to the new key.
  The tenant's seats are released, every stored search vector and keyword entry
  is moved to the new key before any seat starts again (no re-embedding), and
  workspaces start again under a new authority. The tenant is unavailable until
  that step ends: seconds for a small tenant, minutes for a large one (an
  estimated 3 to 4 minutes for each 100,000 stored vectors). Workspaces keep
  their files but not their memory: a long-running process in one is stopped,
  and only a process started to restart on wake starts again by itself.

An emergency rotation is refused, with nothing changed, while a seat of the
tenant does not release or while a catch-up of its stored data is running; run
it again. If its step fails, the report says so (`rekey_unfinished`): a tenant
that sleeps runs the step again at its next wake, before any seat starts, and
for any tenant an emergency rotation run again finishes the step without
making another key. A routine rotation is refused until the step has finished.
Where tenants do not sleep (`MOTET_TENANT_VALKEY_SLEEP` off, as on a local
stack), seats start after a failed step with search part moved, so run the
emergency rotation again at once.

A replaced key is never deleted, and stored record keys are not wrapped again
under the new key: whoever holds an earlier key and the stored data can open
what that key wrapped. An emergency rotation protects what is written after
it, and search; it does not protect what was stored before.

### Performance Impact

Encryption is highly optimized:

- **Encryption overhead**: < 1ms per command
- **Key caching**: Keys cached in memory (no vault lookup per command)
- **Batch operations**: Multiple encryptions parallelized

```python
# Performance metrics automatically tracked
{
    "dek_gen_time_ms": 0.2,      # Generate DEK
    "encryption_time_ms": 0.5,    # Encrypt data
    "dek_wrap_time_ms": 0.3,      # Wrap DEK with KEK
    "total_time_ms": 1.0          # Total overhead
}
```

### Compliance

Motet holds no certification, and nothing on this page is an attestation. Encryption at rest is one control that these frameworks each ask for, which may help when you map Motet to your own obligations:

- **GDPR**: Article 32 (Security of processing)
- **HIPAA**: 164.312(a)(2)(iv) (Encryption and decryption)
- **SOC 2**: CC6.7 (Encryption of data at rest)
- **ISO 27001**: A.10.1.1 (Cryptographic controls)
- **PCI DSS**: 3.4 (Render PAN unreadable)
