# Troubleshooting Guide

For whoever runs a Motet stack or builds on one, when something does not work. Each entry gives the symptoms, the commands that show the cause, and the fixes.

## Check the stack first

### Service status

```bash
# Check all services are running
motet local status

# Check API health
curl $MOTET_API_URL/health

# Check Motet versions (API + workers + siblings; requires auth)
motet version

# Check Redis
redis-cli ping

# Check Postgres
psql $MOTET_AUDIT_DATABASE_URL -c "SELECT 1"
```

### Logs

```bash
# Stream all logs in real-time
motet local logs

# Check worker health
motet workers health
```

### Metrics

```bash
# Check metrics
curl $MOTET_API_URL/metrics

```

### Configuration

```bash
# Verify environment variables
env | grep MOTET_

# Check the operator's MCP server catalog
cat config/operator_mcp_servers.yaml

# Test configuration
python -c "from motet.core.config import get_config; get_config(); print('configuration is valid')"
```

### Connectivity

```bash
# Test Redis connection
redis-cli -u $MOTET_REDIS_URL ping

# Test database connection
psql $MOTET_AUDIT_DATABASE_URL -c "SELECT 1"

# Test API connectivity
curl $MOTET_API_URL/health
```

## Commands and workers

### Command not executing

**Symptoms**: 

- Command queued but not executing
- Tasks stuck in "pending" state
- No worker activity

**Diagnosis**:
```bash
# Check worker status
motet workers health

# Check Redis connection
redis-cli -u redis://localhost:6379/0 ping

# Check worker logs
motet local logs

# Check worker readiness (Taskiq workers advertise here)
motet workers readiness
```

**Solutions**:

1. **Verify Redis Connection**: Ensure Redis is running and accessible
2. **Check Worker Health**: Verify workers are healthy and ready
3. **Verify Command Registration**: Ensure command is registered
4. **Check Components**: Verify a worker of the tenant serves the command's component (the routing error names the component and tenant)
5. **Restart a worker**: `motet workers restart <worker_id>` (`motet workers health` lists the ids)

### Worker not receiving tasks

**Symptoms**: 

- Workers don't appear in worker status
- No tasks being processed
- Workers idle

**Diagnosis**:
```bash
# Check worker status via API (signed out it answers the counts only)
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/workers/readiness

# Check worker status
motet workers readiness
```

**Solutions**:

1. **Check Worker Health**: Verify workers are healthy
2. **Check Redis Connection**: Ensure Redis is accessible
3. **Verify Components**: Ensure the workers serve the components of the commands you send (the `serves` list on each worker)
4. **Check Worker Readiness**: Verify workers are in "ready" state
5. **Restart a worker**: `motet workers restart <worker_id>` (`motet workers health` lists the ids)

**Workers not ready for tasks**:
```bash
# Check worker readiness
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/workers/readiness | jq '.workers | to_entries[] | select(.value.state != "ready")'

# Wait for workers to be ready
# Workers warm up on startup
```

### Worker crashes

**Symptoms**: 

- Workers restarting frequently
- Worker health checks failing
- Memory errors

**Diagnosis**:
```bash
# Check recent worker logs
motet local logs

# Check worker health and resource info
motet workers health

# Check for OOM errors
dmesg | grep -i oom
```

**Solutions**:

1. **Increase Resources**: Allocate more memory/CPU to workers
2. **Check Memory Leaks**: Profile memory usage
3. **Reduce Concurrency**: Lower worker concurrency
4. **Check Dependencies**: Verify all dependencies installed
5. **Review Code**: Check for memory leaks in commands

**High memory usage**:
```bash
# Open Manage to see the workers and seats
motet local manage

# Check worker health and memory info
motet workers health
```

### High latency

**Symptoms**: 

- Commands taking too long
- Slow response times
- Timeout errors

**Diagnosis**:
```bash
# Check how long requests take, and model and tool calls across every organization
curl $MOTET_API_URL/metrics | grep -E "motet_request_latency_seconds|motet_(model|tool)_call_duration_seconds"

# Check whether a provider or a tool is failing
curl $MOTET_API_URL/metrics | grep -E "motet_(model|tool)_call_errors_total"

# Where one slow run spent its time
motet audit task <task_id>

# Check worker count
motet workers health
```

**Solutions**:

1. **Look at the workers**: `motet local manage` opens Manage, whose Seats page lists the workers and seats
2. **Check Network Latency**: Verify network connectivity
3. **Optimize Commands**: Profile and optimize slow commands
4. **Check Resource Usage**: Monitor CPU, memory, GPU usage
5. **Use Parallel Execution**: Use `motet.join()` for independent operations

**Commands timing out**:
```python
# Increase timeout
@motet.command(timeout_seconds=300)  # 5 minutes
def long_running_command(data: MyData, motet: MotetContext) -> Dict[str, Any]:
    ...
```

### Serialization errors

**Symptoms**: 

- "Cannot serialize" errors
- Command execution fails
- Type errors

**Diagnosis**:
```bash
# Check command data types
# Ensure all data is JSON-serializable

# Check logs for serialization errors
motet local logs | grep -i serializ
```

**Solutions**:

1. **Use Pydantic Models**: Ensure command data uses Pydantic models
2. **Check Data Types**: Verify all data is serializable
3. **Avoid Non-Serializable Types**: Don't use file handles, connections, etc.
4. **Check Context**: Ensure MotetContext is properly injected

## Sign-in and access

### Login / SSO not working

**Symptoms**:

- "Sign in with SSO" does nothing or shows an error
- Redirect to Keycloak fails or returns an error page
- After Keycloak login, callback fails or "Invalid or expired authentication state"

**Diagnosis**:

1. **Check that the auth API is loaded** (if the API v1 routers failed to load, auth will 404):
   ```bash
   curl -s $MOTET_API_URL/api/v1/auth/check
   ```
   - If you get **404**: The auth router did not load. Check API container logs for `Failed to load API v1 router` and `auth` in `failed_routers`. Fix the cause (e.g. env/import error) and restart the API.
   - If you get **200**: Check the JSON body.

2. **Interpret `/api/v1/auth/check` response**:
   ```bash
   curl -s $MOTET_API_URL/api/v1/auth/check | jq .
   ```
   - `login_ready: true` → Config and Redis are OK; problem may be Keycloak realm/client or browser (e.g. redirect URI).
   - `login_ready: false` → Read the `errors` array. Common causes:
     - `MOTET_JWT_JWKS_URL is not set` → API env not set; ensure motet-api has JWT/Keycloak env in your `.env` file (see [Authentication](./authentication.md) for the JWT settings and [Configuration Reference](./configuration-reference.md) for the full variable list).
     - `Keycloak config: ...` → Fix issuer/client/URL (e.g. `MOTET_JWT_ISSUER`, `MOTET_KEYCLOAK_PUBLIC_URL`).
     - `Redis: ...` → API cannot reach Redis; check `MOTET_REDIS_URL` and that `redis-tls` is healthy (`motet local logs redis-tls`). A clean clone has no `tls/` material; `motet local up` writes it before starting the proxy.

3. **Ensure Keycloak is running and reachable**:
   ```bash
   motet local status
   curl -s -o /dev/null -w "%{http_code}" http://localhost:8080/realms/motet
   ```
   - Keycloak should be up; realm URL should return 200 (or 401 if realm exists but unauthenticated).

4. **Verify redirect URI**  
   Keycloak client `motet-ai-stack` must have a valid redirect URI for your base URL, e.g. `http://localhost:8000/api/v1/auth/callback`. If you use a different host/port, add that callback URL in Keycloak (Realm → Clients → motet-ai-stack → Valid redirect URIs).

**Solutions**:

1. **Auth 404**: Fix API v1 router loading (see API logs), then restart motet-api.
2. **login_ready false**: Fix the issues listed in `errors` (env vars, Redis, Keycloak config).
3. **Keycloak unreachable**: Start Keycloak and wait for it to be healthy; ensure port 8080 is not in use by something else.
4. **Invalid or expired state**: Usually Redis or timeout; ensure API and `redis-tls` are running and OAuth state TTL (e.g. 600s) is not exceeded (log in again promptly).
5. **`redis-tls:6380` name or service not known**: The TLS proxy is not on the Compose network (often crash-looping because `tls/` was empty). Run `motet local down` then `motet local up`.
6. **Redirect mismatch**: Use the same base URL in the browser as in Keycloak redirect URIs (e.g. `http://localhost:8000` vs `http://127.0.0.1:8000`).

### Authentication failures

**Symptoms**: 

- 401 Unauthorized errors
- JWT validation failures
- Principal/tenant errors

**Diagnosis**:
```bash
# Check JWT configuration
echo $MOTET_JWT_JWKS_URL
echo $MOTET_JWT_ISSUER

# Test authentication
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/identity/me

# Check logs
motet local logs | grep -i auth
```

**Solutions**:

1. **Verify JWT Configuration**: Check JWKS URL and issuer
2. **Check Token Validity**: Ensure token is not expired
3. **Verify Claims**: Check JWT claims match configuration
4. **Check Keycloak**: If using Keycloak, verify it's running
5. **Check Tenant Claims**: `MOTET_JWT_TENANT_CLAIMS` names the claim that carries your tenant

### User grant check failed

**Symptoms**:

- A worker or seat log line `user_grant_check_failed` with an `outcome`, `mode`, the command type, id and tenant
- A vault log line `user_grant_resolve_check_failed` with the same fields
- In `enforce` mode: the command fails with `user grant refused: <outcome>`, or a credential resolve on a user's behalf answers 403

A user grant is the platform's signed statement of which user a command is for ([User grants](./identity-and-authorization.md#user-grants)). In `log` mode the line is the whole event: the command ran. In `enforce` it is why the command did not. The grant itself is never logged.

**Reading the outcome**:

| `outcome` | Meaning | Usual cause |
|---|---|---|
| `missing` | The command arrived with no grant | Minted nowhere: the tenant was in `off` when the root command was dispatched and switched since; a call into a hosted bundle's seat from a bundle that does not name it in `depends_on`; a mint that failed or was refused (look for `user_grant_mint_failed`, or `user_grant_mint_refused` with reason `principal_disabled` or `revocation_unknown`, on the API or platform worker) |
| `expired` | Past its 15 minutes plus the clock skew | A command that waited longer than that between dispatch and run, outside the suspend path that re-mints; or clock drift between the platform and the seat |
| `unknown_kid` | Signed with a key this process does not have | A seat restored from a snapshot older than a key rotation; it gets the keys on its next wake |
| `tid_mismatch`, `sub_mismatch` | The grant names another tenant or principal | A command built for one principal and dispatched as another; report it |
| `root_mismatch` | The grant's root is not this command or one of its cancel scopes | A command re-parented outside its tree; report it |
| `bundle_mismatch`, `unbound` | A hosted bundle's seat got a grant narrowed to another bundle, or not bound to its lease | A call between bundles without the `depends_on` entry |
| `cnf_mismatch` | Bound to a different seat's lease | A command delivered to a seat it was not bound for; report it |
| `check_error:…` | The check itself raised | Report it with the exception name |

**Diagnosis**:
```bash
# The tenant's mode (its own, or empty for the platform default)
motet tenants domain get <tenant_id>

# Who is disabled
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" "$MOTET_API_URL/api/v1/grants/principals/disabled?tenant_id=<tenant_id>"

# The failures, with their outcomes
motet local logs | grep user_grant_check_failed
```

**Solutions**:

1. **Moving a tenant from `log` to `enforce`**: run it in `log` first and clear every `user_grant_check_failed` line; what logs in `log` refuses in `enforce`
2. **`missing` between two hosted bundles**: add the target to the caller's `depends_on` and redeploy the caller
3. **`missing` right after switching a tenant on**: commands dispatched before the switch carry no grant; let them finish
4. **A principal that should be stopped**: `POST /api/v1/grants/principals/{principal_id}/disable`; the ones that should not, `/enable`

## Tools, servers and devices

### MCP server not found

**Symptoms**: 

- Tool execution fails with "MCP server not found"
- Tools not appearing in tool list
- MCP-related errors

**Diagnosis**:
```bash
# Check the mcp bundles installed for the organization
motet deploy list --tenant-id <organization>

# Verify MCP servers registered
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" "$MOTET_API_URL/api/v1/mcp/servers?tenant_id=<organization>"
motet tools list --json

# Check the log of the tenant's running MCP server seats
motet local logs --tenant acme --role mcp_server
```

**Solutions**:

1. **Verify the install**: An organization runs only the `mcp` bundle versions its organization installed. On the local stack, `motet local up` prints each operator server it published; one whose image the engine lacks was skipped (build it, then run `local up` again)
2. **Check the server's state**: `GET /api/v1/mcp/servers` reads `running`, `not_started` (no call has started it yet), `failed` (its last start did not succeed; `last_error` says why) or `disabled`
3. **Verify Transport**: Check the server's `server.yaml` stdio vs HTTP settings (`motet bundle lint <dir>`)
4. **Check the Image**: The server runs from the image its version pinned at publish; a fix in the image is a new version to publish
5. **Restart the service**: `motet mcp restart <service_id>` ends one server's running seats; its next call starts a new one

### MCP tools hang / time out (especially across conversations)

**Symptoms**:

- MCP tool calls appear to "hang" until the request timeout
- Works in one conversation but fails in another for the same user

**Likely Causes**:

- The server did not answer within its `call_timeout_seconds`
- A server with `lifecycle_duration: conversation` runs one instance per conversation, each in a seat of its own, so one conversation's instance can fail or start slowly while another's answers

**Quick Checks**:

- Verify the server's installed `server.yaml` has the intended `visibility` and `lifecycle_duration` (a change is a new version to publish and install)
- Restart the server (`motet mcp restart <service_id>`): its next call starts a new seat
- See the [MCP servers reference](./mcp-servers-reference.md#isolation-and-sharing-fields) for who shares an instance and how long it lives

### Device tools missing or failing

A device tool is offered only while a device **of the person the turn runs for** is connected and offers that tool. The symptoms, the commands that show the cause and the fixes are in [Connect your machine as a device](./connect-your-machine-as-a-device.md#when-a-device-tool-is-missing-or-fails).

## Memory and schedules

### Memory not storing

**Symptoms**: 

- Memory operations fail silently
- Memory not persisting
- Vector search not working

**Diagnosis**:
```bash
# Check vector backend health
curl $MOTET_API_URL/health/vector

# Check memory configuration
echo $MOTET_ENABLE_VECTOR_MEMORY

# Check Valkey (memory vector index)
redis-cli -u $MOTET_REDIS_URL PING
```

**Solutions**:

1. **Enable Vector Memory**: Set `MOTET_ENABLE_VECTOR_MEMORY=true`
2. **Check Backend**: Verify Valkey is running (memory uses Valkey Search)
3. **Check Valkey**: Ensure Valkey/Redis is reachable for the memory vector index
4. **Check Permissions**: Verify write permissions for memory storage
5. **Check Logs**: Review memory operation logs for errors

### Schedule not executing

**Symptoms**: Schedule created but never executes

**Diagnosis**:
```bash
# Check schedule status
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/schedules/{schedule_id}

# Check scheduler is running
motet local status

# Is it due? (the platform worker's due set, scored by Unix time)
redis-cli
> ZSCORE motet:schedules:due {schedule_id}
```

Schedules are stored by the platform (Postgres, `catalog.schedules`); the
API above reads them. A schedule that is not active, or not due again, is
not in the due set.

**Solutions**:

1. Ensure the scheduler is running
2. Verify cron expression is valid
3. Check schedule is ACTIVE status
4. Verify scheduled_at is in the future
5. Check worker availability
6. Check the platform worker is running: it runs every schedule check and fire

A schedule that ended `failed`, and what its statuses mean: [Run work on a schedule](./scheduled-commands.md#when-a-schedule-stops-running).

## Getting help

### Where to get help

- **GitHub Issues**: report bugs and ask questions at https://github.com/motet-ai/motet/issues
- **Email**: `hello@motet.dev`
- **Code Examples**: Check `motet-sdk/examples/bundles/`

### Providing information

When asking for help, provide:

1. **Error Message**: Full error message and stack trace
2. **Configuration**: Relevant environment variables (sanitized)
3. **Logs**: Relevant log excerpts
4. **Steps to Reproduce**: Clear steps to reproduce issue
5. **Expected vs Actual**: What you expected vs what happened

## The limits

- Commands that start `motet local` act on the local stack only.
- This page does not list the error `code`s a client receives. [Errors and retries](./errors-and-retries.md) does.
- It does not follow one turn or command end to end. [Observability & Debugging](./observability-debugging.md) does.

## Where to go next

- [Observability & Debugging](./observability-debugging.md): tracing one turn or command end to end
- [Configuration Reference](./configuration-reference.md): the settings the fixes here change
- [Errors and retries](./errors-and-retries.md): what each error `code` means to a client
- [Run work on a schedule](./scheduled-commands.md#when-a-schedule-stops-running): a schedule that ended `failed`
