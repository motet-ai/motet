# Quick Start Guide

For a developer trying Motet for the first time: get up and running in 30 minutes. This guide runs the whole stack on your machine with Docker, then runs your first command and verifies the setup. Every sample after [The API URL](#the-api-url) works the same against a hosted stack once `MOTET_API_URL` names it.

## Prerequisites

Before you begin, ensure you have:

- **Python 3.14** installed (the repo's `.python-version`; `uv sync` uses an installed 3.14 or downloads one)
- **A C compiler** (`uv sync` builds one small package from source): the Xcode Command Line Tools on macOS
  (`xcode-select --install`), `build-essential` on Debian and Ubuntu
- **[uv](https://docs.astral.sh/uv/)** installed (installs dependencies from `uv.lock`)
- **Docker** and **Docker Compose** installed
- **Git** installed
- Basic familiarity with terminal/command line
- **At least one model provider API key** — chat and agents will not get a model reply without it

## Model API key

Put the key in a `.env` file in the **repo root before** `motet local up`. Docker Compose reads that file and passes the value into the API and workers.

The stack default is Anthropic Claude Haiku 5.5 (`claude-haiku-5-5`):

```bash
MOTET_ANTHROPIC_API_KEY=your-anthropic-key-here
```

Add other provider keys only for models you will select. Every setting is read from its `MOTET_` name only; provider key names are on [Supported models](./supported-models.md) and [Configuration Reference](./configuration-reference.md#model-configuration).

## Install and start the stack

Docker is required. `motet local` starts the distributed Compose stack:

```bash
# Clone the repository
git clone https://github.com/motet-ai/motet.git
cd motet

# Install the runtime and SDK in editable mode from uv.lock so motet uses repo code
uv sync
source .venv/bin/activate   # On Windows: .venv\Scripts\activate

# Start the distributed stack. Pulls ghcr.io/motet-ai/<image>:v<version> (public, no login);
# a pre-release version builds its images from this tree. --build rebuilds from this tree.
motet local up

# Check stack status + worker readiness summary
motet local status

# Optional diagnostics
motet local doctor

# Open local management UI
motet local manage
```

This starts:

- **API Server**: FastAPI application (http://localhost:8000)
- **Workers**: Distributed task execution workers
- **Redis**: Message broker and state storage
- **Postgres**: The command audit record, the vault's rows and the catalogs

The stack sets Redis, Postgres, and the rest of the runtime configuration. Model calls still use the key from [Model API key](#model-api-key).

Starting Redis, Postgres, workers, and the API as host processes — without Compose — is unsupported. Use `motet local up`.

## Log in

The stack seeds a Keycloak realm (`motet`) with three users, so there is nothing to create before you can sign in:

| Username | Password | Use it for |
|---|---|---|
| `motet-admin` | `RootPassword1!` | Platform admin (role `motet-admin`, organization `operator`, the staff organization) — Manage for every organization through the organization selector in the header, plus Chat Explorer |
| `acme-user` | `AcmeUser1!` | Regular user (member) in the sample `acme` organization |
| `acme-admin` | `AcmeAdmin1!` | Tenant admin for `acme` (role `tenant-admin` through acme's own group `roles/tenant-admin`): audit, logs, cost and event handlers for that tenant |

- **Chat Explorer** (`http://localhost:8000/chat/`) and **Manage** (`http://localhost:8000/manage/`) show a sign-in page when you are signed out. Click **Sign in with SSO** and use any of the three users. Platform actions in Manage — terminating workers, the organization catalog, seats — require `motet-admin`; an organization's own admin pages (Organization, bundles, credentials, budgets, audit) take `acme-admin` too. Manage opens on **Home** for `acme-admin` and on **Infrastructure › Seats** for `motet-admin`. Its menu is grouped by job (Activity, Oversight, Privacy, Agents, Automations, Tools and skills, Data, Credentials, Cost, Organization), with a **Platform operator** group for `motet-admin`; an entry's pages are tabs (Activity's Runs, Logs, Audit and Agent actions share one time range), and **Help** in the header holds the API reference and Documentation. A member who approves requests or reviews agent actions gets only those pages. Anyone else, such as `acme-user`, is told that Manage is for administrators.
- **One sign-in, an organization per tab.** Chat Explorer and Manage share one sign-in, which covers every organization you belong to. Each tab works in one of them, the one its address names (`/chat/<organization>`, `/manage/<organization>/...`); when you belong to more than one, switch with the organization and project menu at the left of Chat Explorer's header (in Manage, **Switch organization** in the account menu, top right). Switching loads the other organization's address and never signs you in again, so two tabs can work in two organizations at once. `/chat` and `/manage` on their own open the organization you used last in this browser. An address that names an organization you are not in shows a page that says so, with links to yours. In Chat Explorer the address also names the open conversation (`/chat/<organization>/c/<conversation>`), so a conversation can be bookmarked and reloaded. In Manage, the organization selector in the header is different: it is the organization a platform admin is viewing, not the one you act in.
- **Roles are per organization.** You hold a role in an organization through that organization's own group in Keycloak, `roles/<role>`; `acme-admin` is acme's admin through acme's `roles/tenant-admin`, and an admin of one organization is a plain member of any other. `motet-admin` applies only in `operator`.
- **CLI**: `motet auth login` authenticates with the same users. If you belong to more than one organization, choose the one commands act in with `motet org use <organization>` (`motet org list` shows yours), or name it for one command with `motet --org <organization> ...`.
- **Keycloak admin console** (`http://localhost:8080/admin`, `admin` / `admin` by default) is where you add users, organizations and their members, and role groups (Groups › `orgs` › `<organization>` › `roles`) beyond the seeded ones.

These are development defaults. Change them on any shared or hosted stack.

## Send your first message

### The API URL

Every sample in these docs calls the API at `$MOTET_API_URL`. Set it once in your shell. For the local stack:

```bash
export MOTET_API_URL=http://localhost:8000
```

For a hosted stack, set it to that stack's URL instead (`https://<your stack's host>`). The `motet` CLI reads the same variable, after `--api-url` and before `motet setup set --api-url` ([CLI reference](./motet-cli-reference.md)). Python samples read it with `os.environ["MOTET_API_URL"]` and JavaScript samples with `process.env.MOTET_API_URL`.

### Using the API

`/health` needs no credential:

```bash
curl $MOTET_API_URL/health
```

Every `/api/v1` call carries a token in `Authorization: Bearer <token>`. Get one by signing in as `acme-user`:

```bash
motet auth login
```

It opens the browser; after you sign in, the CLI receives the token itself, stores it for that API URL and prints `Signed in to http://localhost:8000 as ...`. The CLI refreshes it when it expires. For curl and scripts, export a token:

```bash
export MOTET_JWT_TOKEN=$(motet auth token)
```

That token expires within minutes, and the CLI does not refresh a token it reads from `MOTET_JWT_TOKEN`; when a call answers `401`, run the export again (`auth token` refreshes the stored sign-in first). Unset `MOTET_JWT_TOKEN` before using the CLI's own sign-in again. For a credential that lasts, an admin creates a service account ([Service Accounts](./authentication.md#service-accounts)); its `sa_...` token goes in the same header.

Send a message and stream the reply over SSE:

```bash
curl -N -X POST $MOTET_API_URL/api/v1/chat \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [
      {"role": "user", "content": "Hello! Can you help me with a task?"}
    ],
    "stream": true
  }'
```

`token` frames carry the reply as it is written, and the last frame is `end` with the whole reply in `content`. [Chat stream reference](./chat-stream-reference.md) lists every frame. The first turn after the stack starts may answer `error` with `code: "tenant_waking"` while the tenant's seats start; send it again after `retry_after_seconds`.

### Using Python

Create `test_chat.py`. It is an ordinary HTTP client, so it runs anywhere Python does:

```python
import json
import os
import urllib.request

request = urllib.request.Request(
    f"{os.environ['MOTET_API_URL']}/api/v1/chat",
    data=json.dumps({
        "messages": [{"role": "user", "content": "Hello! Can you help me with a task?"}],
    }).encode("utf-8"),
    headers={
        "Authorization": f"Bearer {os.environ['MOTET_JWT_TOKEN']}",
        "Content-Type": "application/json",
    },
)
with urllib.request.urlopen(request) as response:
    print(json.load(response)["content"])
```

Run it:
```bash
python test_chat.py
```

Without `"stream": true` the reply comes back whole, as `{"content": ..., "citations": [...], "stop_reason": ...}` (`citations` as on the stream's `end` frame). A failure is an HTTP error with `detail`, `code` and `retryable` ([Errors](./api-reference.md#errors)).

### Using the CLI

```bash
# Direct message
motet chat --message "Hello! Can you help me?"

# Stream the response in real time
motet chat --message "Hello!" --stream
```

## Check the stack

### Check API health

```bash
curl $MOTET_API_URL/health
```

Expected response:
```json
{
  "status": "ok",
  "components": {
    "memory": true,
    "redis": true,
    "vector": true,
    "orchestrator": true
  },
  "platform": {
    "status": "ok",
    "heartbeat_age_seconds": 2.1,
    "members_live": 1
  }
}
```

`/health` is a liveness check: `status` is `ok` whenever the API answers. Read the `components` flags and `platform.status` (`ok`, `stale`, `down` or `unknown`); while the platform is `stale` or `down`, tenants do not wake and schedules do not fire.

### Check worker status

```bash
motet workers readiness
```

### Check metrics

```bash
# Metrics endpoint
curl $MOTET_API_URL/metrics
```

### Test distributed execution

```bash
motet chat --message "What is 2 + 2?"
```

If you see a streamed response, the full distributed stack (API, workers, Redis) is operational.

You can also open the management UI directly:

```bash
motet local manage --wait
```

## When a step fails

### `motet: command not found`

**Error**: `zsh: command not found: motet` (or `bash: motet: command not found`)

**Cause**: The `motet` command is provided by this project and is only available after installing the package.

**Solution**:
```bash
# From the repository root
uv sync
source .venv/bin/activate   # On Windows: .venv\Scripts\activate

# Then run
motet local up
```

Use `motet local up --build` when you are changing Motet image contents. On a pre-release checkout (a `.dev` / `rc` version) the images are built from the tree, and `local up` rebuilds them by itself when the requirements or image Dockerfiles change.

### Sign in with SSO fails on redis-tls

**Error**: `Login initiation failed: Error -2 connecting to redis-tls:6380. Name or service not known`

The API stores SSO state in Redis through the `redis-tls` proxy. A clean clone
does not include `tls/` (it is gitignored). If that proxy is not running,
`redis-tls` does not resolve on the Compose network.

**Solution**:
```bash
motet local status
motet local logs redis-tls

# local up writes tls/ when it is missing, then starts the proxy
motet local down
motet local up
```

Do not start a standalone `redis` container on the host. Compose already runs
the platform's Valkey (`redis`, behind its TLS proxy; the API's hostname is
`redis-tls`, not `localhost`), and each tenant's keys are in a Valkey of its
own (a `valkey_*` seat) that the platform starts.

### Workers not starting

**Error**: Workers don't appear in status

**Solution**:
```bash
# Check a tenant's worker seat logs
motet local logs --tenant acme --role worker

# Restart the stack: parks the seats and warms acme's again
motet local restart

# Check worker app configuration
# Ensure MOTET_REDIS_URL is set correctly
```

### MCP servers not found

**Error**: `MCP server not found` or tool execution fails

**Solution**:
```bash
# Check the MCP servers installed for your organization (mcp bundles)
motet deploy list --tenant-id acme

# Verify MCP servers are registered
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" $MOTET_API_URL/api/v1/mcp/servers

# Check the log of the tenant's running MCP server seats (a server starts on its first call)
motet local logs --tenant acme --role mcp_server
```

### Import errors

**Error**: `ModuleNotFoundError` or import issues

**Solution**:
```bash
# Ensure you're in the virtual environment
source .venv/bin/activate

# Reinstall dependencies from uv.lock
uv sync

# Check Python path
python -c "import sys; print(sys.path)"
```

### Port conflicts

**Error**: Port already in use

**Solution**:
```bash
# Find process using port
lsof -i :8000  # For API
lsof -i :6379  # For Redis
lsof -i :5432  # For Postgres

# Kill process or change the port via motet local manage
```

## The limits

- Without a model provider API key, chat and agents get no model reply.
- Starting Redis, Postgres, workers, and the API as host processes, without Compose, is unsupported.
- The seeded users and passwords are development defaults. Change them on any shared or hosted stack.
- A token from `motet auth token` expires within minutes, and the CLI does not refresh a token it reads from `MOTET_JWT_TOKEN`.
- The first turn after the stack starts may answer `tenant_waking` while the tenant's seats start.
- This guide does not write a command. [Building your first command](./building-your-first-command.md) does, as a bundle you test and publish.

## Where to go next

- [Chat Explorer](./chat-explorer.md): the stack you just started, through a real chat UI
- [Building your first command](./building-your-first-command.md): the hello-world command as a bundle you publish
- [Core Concepts Overview](./core-concepts-overview.md): how the parts you just ran fit together
- [The OpenAI-compatible endpoint](./openai-compatible-endpoint.md): point an OpenAI client at Motet (`MOTET_OPENAI_COMPAT_ENABLED=true`)
- [Troubleshooting Guide](./troubleshooting-guide.md): when a step here does not work
