## Package: motet_sdk.cli

**`motet` implementation** shipped inside **`motet-sdk`**: bundle lifecycle, local stack, deploy, chat, artifacts, models, tools, workers, vault, identity, cost, provider keys (`providers`), skills, devices (`device`), the audit record (`audit`), user grants (`grants`), MCP services (`mcp`), your lockbox (`lockbox`), the onboarding docs (`docs`), and operational subcommands. It never imports the Motet runtime: `pip install "motet-sdk[cli]"` alone runs every command (a unit test imports every module with `motet` unavailable).

### Purpose

- **Author bundles** (`bundle init`, `lint`, `check`, `run`, `test`, `hot-deploy`, `secrets list|set|clear`): `init` scaffolds a hosted bundle a tenant can publish (`_scaffold.py`: manifest with `permissions`, `config/exec.yaml`, an example command and tool, tests). `lint`, `check`, `run` and `test` need no Motet API (`check`, `run` and `test` need Docker; `run --in-process` does not); the rest run against a running Motet API. `lint` and `check` run the platform's linter as its own process plus the SDK's contract checks (`motet_sdk.bundle_build.contract`); `check` fails a bundle that is not hosted unless `--platform-bundle`. A `runtime: node26` bundle takes the same `check` (plus `tsc --noEmit` when it has a `tsconfig.json`), `run` (its own `@motet/sdk` host; `--in-process` is Python's only) and `test` (`npm test` with its dev dependencies); An author without Python installs this CLI with `uv tool install "motet-sdk[cli]"`, which brings its own Python. `bundle secrets` sets, lists and clears the values an admin sets on an installed bundle (its manifest's `secrets:`); a value is never printed. `bundle hot-deploy` on the local stack copies the bundle into `.motet/hot_deploy/` (mounted at `/tmp/imf_dev` in the platform and every seat) before each deploy; against another stack it syncs into each target container over Mutagen.
- **Run local stacks** (`local up` / `down` / `status`) from a clone of the Motet repository: the stack is the clone's `docker-compose.distributed.yml`, found in the current folder or one above it, or named by **`MOTET_COMPOSE_FILE`**. Outside a clone these commands stop and say so; every other command talks to the API at `--api-url`. `local up` and `local recreate` write `tls/` when it is missing so the `redis-tls` proxy can start on a clean clone, and the device relay's certificate (`tls/device-relay.crt`, `.key` and `device-relay-ca.crt`, for `localhost` and `device-relay`) when it is missing, and again when a device could no longer verify the relay with it (expired or within 7 days of expiring, or a CA not marked as signing certificates); they need `openssl` for it and stop if it fails. After a replacement they say that the relay has to restart and each device has to register again. `local up` creates the seat templates (`worker-1`, `media-1`, `seat-runtime`, Compose profile `seat-templates`) stopped: every tenant's workers and its MCP server, workspace and Valkey seats are cloned from them on demand, and `local up` warms `acme`'s once the platform serves (`--no-warm` skips it, `--warm-tenant` names others). `local status` lists the seats; `local logs --tenant/--role/--seat` reads one; `local restart` restarts the Compose services, parks the running seats (a restarted seat would hold a revoked lease) and warms `acme` again; `local down` removes the stack's seats (every container of each, a gated workspace's egress gate among them) and templates with it. Seat commands act on this stack's seats only: a seat whose `motet.seat.stack` label names another Compose project belongs to another stack on the same daemon and is left alone. `local mode lima` (or `--worker-backend firecracker`) points `platform` at a Firecracker host agent (`motet-firecracker`) the same way a KVM deploy does and, on a Mac, runs Compose inside the Lima VM so seats and Valkey share one Linux host. The agent must inherit the vault resolve URL (`MOTET_FC_GUEST_VAULT_RESOLVE_URL`; seats read the vault with a lease) so woken seats can read credentials; seats get the platform's provider keys from the API over that URL, so the keys go in the Compose stack's `MOTET_<PROVIDER>_API_KEY` settings; `local up` refuses an agent that lacks the resolve URL. `local restart` keeps that mode (re-stops Compose `worker-1` / `worker-2` unless `--keep-compose-workers`). `local status` and `local doctor` count workers from `/api/v1/workers/readiness` and report the platform worker from its member rows in the Compose Valkey (`motet:platform:members`, written in the last minute); `local doctor` counts services from `docker compose ps --format json`, one object per line or a single array.
- **Operate deployments** with the same verbs as HTTP (`command`, `chat`, `deploy`, `workers`, `workflows`, `conversations`, etc.) over the public API. `motet workers ensure-seat <tenant_id>` wakes a Firecracker seat (or claims a running blank on Docker).
- **Connect a device** (`device`): register this machine for the signed-in person (its key made here), choose what it shares, and run the device runtime (`motet-device`) that links it to the organization's agents.
- **Deploy tooling** for hosted stacks is a separate CLI, not part of ``motet``.

- **Script it**: every command exits non-zero on failure (`1`; `2` for a usage error). With `--json`, every listing and describe command prints the API's answer (`chat --stream --json` prints one JSON object a line, an event of the turn each), and any failure prints `{"ok": false, "error": {"kind", "message", "status", "hint", "details"}}` on stdout.

### Structure

- **`main.py`**: Click entry wiring and command registration; the root group is **`_output.MotetGroup`**.
- **`_output.py`**: the output contract: `CliError` (a failure with a `kind`), `json_option` / `json_flag`, `emit_json`, `cli_failure`, and `MotetGroup`, which notices `--json`, turns any exception a command raises into a `CliError` (so commands carry no catch-alls; `MOTET_CLI_TRACEBACK=1` keeps the traceback), and prints every failure as the JSON error document with the right exit code.
- **`_api.py`**, **`_auth.py`**, **`_config.py`**, **`_logging.py`**: HTTP client (an API error is `CliError(kind="api")` with its status, an unreachable API `kind="connection"`; a 401 for an expired stored sign-in is refreshed once and retried once, else `kind="auth"` "Your sign-in to <url> has expired"), auth headers and the credential store keyed by API URL (`stack_key`), config resolution, logging.
- **`auth.py`**: `auth login` listens on `127.0.0.1` for the browser's one-time code and redeems it with a verifier only the CLI holds (`POST /api/v1/auth/cli-token`); `--manual` shows a `store-token` command instead. `status`, `logout`, `store-token` and `token` act on the `--api-url` in use. Login and status say which organization commands act in when the sign-in serves several.
- **`org.py`**: `org list` and `org use` (the default organization per stored sign-in); the root `--org` lives on `main.py`'s group.
- **`_scaffold.py`**: the files `bundle init` writes.
- Resource modules mirror API areas: **`artifacts.py`**, **`chat.py`**, **`commands.py`**, **`skills.py`**, **`vault.py`**, **`workers.py`**, **`version.py`**, **`tenants.py`**, … — each maps CLI flags to **`/api/v1/...`** calls. ``motet version`` inspects the running stack (API, workers, configured siblings); ``motet --version`` is the local package version.

### Usage

#### Command Management
```bash
motet command list # List commands (includes description + schema yes/no)
motet command info <name> # Details including description and data_schema JSON
motet command run <name> --data '{}' # Execute a command (--json for the answer alone; a failed command exits 1)
```
Every `/api/v1` route a person can call has a CLI command; `tests/unit/cli/test_api_coverage.py` holds that.
Deploy commands via bundles: `motet bundle init`, `motet bundle lint`, `motet bundle check`, then `motet deploy dir-deploy .` or `motet deploy git-deploy ...`. Every command exits non-zero on failure and, with `--json`, prints its answer or `{"ok": false, "error": {...}}` on stdout.

#### Local Stack
```bash
motet local up # Start distributed stack (writes tls/ if missing), create the seat templates, warm acme
motet local up --no-warm # Same, without warming acme's seats
motet local up --worker-backend firecracker # Lifecycle via motet-firecracker
motet local down # Stop stack: its seats and templates (stops Firecracker seats if the agent is up)
motet local restart # Compose restart, park every running seat, warm acme (seats come back with the checkout's code)
motet local status # Compose ps, the tenants' seats, workers readiness summary
motet local manage # Open local manage UI in browser
motet local logs --follow # Tail all stack logs
motet local logs --tenant acme --role worker --follow # One tenant's seat
motet local doctor # Validate docker/compose/readiness
```

#### Workers
```bash
motet workers readiness # Worker readiness summary
motet workers health # Worker health status
motet workers skill-workspaces # Active skill workspace bindings
```

#### Devices
```bash
motet device connect                                            # One step: sign in if needed, ask what to share, register, start
motet device register --name my-mac --share ~/projects --exec   # Register this machine; its key is made here
motet device configure --share ~/notes --clipboard              # Change what it shares; a running device restarts to apply it
motet device start                                              # Run the device runtime in the background; says if it connected
motet device start --at-login                                   # ...and at each login (launchd agent / systemd user unit)
motet device status                                             # Registration, settings, running, connected or the last error
motet device logs --follow                                      # The runtime's log
motet device stop                                               # Stop the runtime and take it out of login
motet device list                                               # Your registered devices
motet device revoke [device_id]                                 # Revoke a device (by default this one)
```

#### Chat
```bash
motet chat --message "Hello" # Chat with AI agent
motet chat --message "Hi" --stream # Stream response
motet chat --message "Hi" --json # The whole answer as JSON
motet chat --message "Hi" --stream --json # Every event of the turn, one JSON object a line
motet chat --message "Debate this" --agent roundtable.facilitator # Another agent (a new conversation; follow-ups stay with it)
motet chat --message "Hello" --provider openai --model-name gpt-4o
motet chat --message "What does my contract say about notice?" # The agent searches your files
```

#### Models
```bash
motet models # List all models
motet models --provider openai # Filter by provider
```

#### Tools
```bash
motet tools call --name <tool> --params '{}' # Execute a tool
```

#### Skills
```bash
motet skills list # List installed Agent Skills
motet skills list --bundle-id demo # Filter skills by bundle
```

#### Workflows
```bash
motet workflows list # List workflows (GET /api/v1/workflows)
motet workflows validate --yaml-file wf.yaml
motet workflows register --yaml-file wf.yaml [--replace]
motet workflows share user.<handle>.<name> [--stop]   # with the project it was registered in
motet workflows unregister user.<handle>.<name>
motet workflows execute --workflow-id <id> --workflow-name <name> --steps <steps.json>
```

#### Memories
```bash
motet memories list # Your facts, then the project's (GET /api/v1/memories/facts)
motet memories list --kind preference --status held --contains lisbon --json # Filters run in the CLI
motet memories search "what do I eat?" # Your facts and the project's by meaning (GET /api/v1/memories/facts/search)
motet memories search --conversations "what did we decide about the boat last week?" # What was said, with dates
motet memories remember --text "I'm vegetarian" --kind preference --subject diet [--entity X] [--pin]
motet memories edit <fact_id> --text "..." [--kind K] [--subject S] [--pin/--no-pin]
motet memories confirm <fact_id> # Confirm an inferred or held fact
motet memories forget <fact_id> [<fact_id> ...]
```

Tenant admins (a platform admin for any tenant) use `memories admin`; each command takes `--tenant-id` / `--project-id` (default: your own). `person` shows a person's facts without text; `view`, `export` and `forget-person` need `--reason` and write an Audit row before they read or delete.

```bash
motet memories admin summary # Facts counted per person and for the project
motet memories admin person <principal_id> # Kind, source, status, dates; no text
motet memories admin view <principal_id> --reason "Support ticket 4411" [--fact-id ID ...]
motet memories admin export <principal_id> --reason "The person asked for their data"
motet memories admin forget-person <principal_id> (--fact-id ID ... | --all) --reason "..." [--yes]
motet memories admin project list|remember|forget # The project's own facts
motet memories admin policy show [--agent-id core.default] # Stored and effective memory policy
```

#### Audit and grants (admin)
```bash
motet audit list --status failed --since 2026-10-18T00:00:00Z   # The command audit record, newest first; prints the next --cursor
motet audit list --principal-id user-1 --command-type core.agent_turn --json
motet audit principals ada                                       # People to filter by (name, email or id)
motet grants disable user-1                                      # No new grants, no credential resolves, and the API refuses their tokens
motet grants enable user-1
motet grants sign-out user-1                                     # Signed out everywhere, still enabled
motet grants disabled                                            # The tenant's disabled principals
motet grants revoke <jti>                                        # One grant, by the jti the audit record shows
```
A tenant admin works on their own tenant; a platform admin names one with `--tenant-id` (`audit list` without it reads every tenant).

#### MCP servers (operator)
```bash
motet mcp list [--tenant-id acme]                    # Each server's organization, state, tools and running seats
motet mcp restart github                             # The organization is found from the listing
motet mcp restart github --tenant-id acme            # Ends its running seats; its next call starts a new one
motet mcp disable github --tenant-id acme / motet mcp enable github --tenant-id acme
```
A server is `running`, `not_started` (its seat starts on its first call) or `disabled`. An action is done when it answers. Pass `--tenant-id` when several organizations have a server of that id. Actions need the platform role.

#### Your lockbox
```bash
motet lockbox list                                   # The services you have or are asked for, and the others you can add
motet lockbox show github                            # State, the account it acts as, expiry, what uses it
motet lockbox connect google_workspace               # Sign in in your browser; waits for the callback
motet lockbox connect linear --no-browser            # Prints the URL instead (e.g. on a remote machine)
printf '%s' "$TOKEN" | motet lockbox add github      # A pasted token, read from standard input only
motet lockbox add github --this-project --allow github   # This project's own entry; let the github server use it
motet lockbox allow github github [--off]            # Let an MCP server use an entry in your project
motet lockbox refresh google_workspace
motet lockbox remove github --yes                    # A sign-in is revoked at its provider when it can be
```
The lockbox holds the accounts and tokens agents use for you: an entry serves every project of your organization unless `--this-project` (on `connect` and `add`) makes it your current project's own. The API checks a token with its provider before storing it and never returns a value; the CLI sends a token once and never sees one again. `motet vault` is the raw credential store beneath (rows by id); the lockbox is a person's own entries above it. `motet vault mcp-env --server <id>` shows which of an MCP server's variables are set for you and which credential fills each (your own entry with its scope, account and a token's last four; your organization's key; the platform's), or why one is missing. It prints no value (`--json` for data).

#### The organization's lockbox (its admins)
```bash
motet lockbox org list [--tenant-id acme]            # Its entries, servers with a key of their own, what needs you
printf '%s' "$BOT_TOKEN" | motet lockbox org add github   # The organization's token, checked first, never shown again
motet lockbox org share github triage/bot            # Runs as triage/bot (a bundle's run_as) may use it in this project
motet lockbox org use github github                  # ...through the github server (a share switches none on)
motet lockbox org use github github --off            # Switch an installed server's use in this project
motet lockbox org check github
motet lockbox org remove github --yes
```
An organization entry is a token of an account the organization owns (a bot or team account). Servers installed to act as the organization use it, and so does work that runs as a service principal an admin shared it with; a person's own call never does. Only the organization's admin runs these (`--tenant-id` for a platform admin).

#### Docs
```bash
motet docs list                              # Every onboarding page by section
motet docs search "memory policy"           # Pages with every word
motet docs get sdk-reference --out sdk.md
```

#### Traces (CLI-only)
```bash
motet traces list --limit 10 # List recent traces
motet traces show --trace-id <id> # Show specific trace
motet traces replay --trace-id <id> # Replay trace
motet traces watch --duration 10 # Watch live events
```

### Authentication

The CLI supports multiple authentication methods (see [Authentication](../../../../docs/developer_onboarding/authentication.md)):

1. **JWT Token** (Production): `export MOTET_JWT_TOKEN="eyJhbGc..."`
2. **Service Account Token** (Automation): `export MOTET_SERVICE_ACCOUNT_TOKEN="sa_..."`
3. **Stored sign-in** (one per API URL, in `~/.motet/credentials.json`): `motet auth login --api-url <url>` signs in through the browser and the CLI receives the token and a refresh handle itself; `auth store-token` stores a token by hand (not renewed); `service-account create --store` stores a service-account token. An expired sign-in is renewed once on a 401 with its refresh handle, which each renewal replaces; when that fails the command says to run `auth login` again.
4. **Header-Based Auth** (Dev Mode): `export MOTET_TENANT_ID="acme"` (and optionally `MOTET_PRINCIPAL_ID`)

A sign-in serves every organization the person belongs to. Commands send `X-Motet-Organization` from the root `--org` (`motet --org demo-org memories list`), else `MOTET_ORGANIZATION`, else the default `motet org use <org>` stored for the API URL's sign-in; `motet org list` shows yours (`org.py`).

#### Service Account Management

```bash
# Create service account
motet service-account create \
 --name "ci-pipeline" \
 --tenant "acme-corp" \
 --roles "ci" \
 --expires-days 365 \
 --store

# List service accounts (your tenant's; a platform admin sees every tenant's, --tenant narrows)
motet service-account list

# Revoke service account
motet service-account revoke <token-id>
```

### Adding a command group

1. Add a module in `motet_sdk/cli/` that defines a click group (for example `workflows_group = click.Group("workflows")` with its commands).
2. Register it in `main.py` with `main_group.add_command(...)`.
3. Add tests under `tests/unit/cli/` and check `motet <group> --help`.
4. Add the group to the "All groups" table in `docs/developer_onboarding/motet-cli-reference.md`. `tests/unit/cli/test_api_coverage.py` holds that table to the registered groups and every `/api/v1` route to a CLI caller: a route the CLI does not reach is listed there with the command that would close it, so remove the entry when you add the command.

### Related

- CLI quickstart in package README: **`motet-sdk/README.md`**
- REST layout (runtime): **`motet/interfaces/api/v1/README.md`** (Motet repo)
