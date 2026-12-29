# Motet CLI Reference

For anyone who drives Motet from a terminal, a script or a coding agent. This page lists every `motet` group and its subcommands, with the commands for the common jobs first.

Complete reference for `motet` commands and subcommands. Deploy tooling for
EC2 and Firecracker hosts is a separate CLI that the published snapshot does not
include.

`motet` is the `motet_sdk.cli` package. It is also installed as `motet-cli`, the same command under a longer name, so scripts that call `motet-cli` keep working. `pip install "motet-sdk[cli]"`
installs it with no Motet runtime: the bundle loop (`bundle init`, `lint`,
`run`, `test`, `check`) needs only the SDK and Docker, and every other group
talks to a stack over its API.

## Quick Start

```bash
# Top-level help
motet --help

# Group help
motet <group> --help

# Nested group help (example)
motet memories admin --help
```

## Common Workflows

### Start local stack

The local stack runs from a clone of the Motet repository: run these from the clone (any folder in it), or set `MOTET_COMPOSE_FILE` to the clone's `docker-compose.distributed.yml`. Anywhere else they stop and say so. Every other command needs no clone; it talks to the API at `--api-url`.

```bash
motet local up            # pull ghcr.io/motet-ai/<image>:v<version> (public; a pre-release version builds)
motet local up --build    # rebuild Motet images from this tree
motet local mode lima     # persist: Compose + Firecracker seats in the Lima VM
motet local up            # follows the saved mode (or --worker-backend firecracker)
motet local status
motet local doctor
motet local manage
```

`local status` and `local doctor` end with a readiness line: workers ready out of the total the readiness API shows you, and whether the platform worker is present, read from the platform's member rows in the stack's Valkey (`present (platform_a)`, `missing`, or `unknown` when Valkey cannot be read). `local doctor` also counts the services `docker compose ps` lists.

### Connect your machine as a device

```bash
pip install motet-device                                   # the device runtime (brings the motet CLI)
motet auth login --api-url https://motet.example.com   # once per API URL
motet device connect --share ~/work --exec                 # signs in if needed, registers, starts; --at-login to keep it
motet device status                                        # running? connected? the last error if not
```

See [Connect your machine as a device](./connect-your-machine-as-a-device.md) for what each setting turns on.

### Fast local bundle iteration

```bash
# Hot deploy (Mutagen sync)
motet bundle hot-deploy .
```

### Standard bundle deployment

```bash
# A tools bundle a tenant can publish: manifest with permissions, config/exec.yaml,
# an example command and tool, and tests (--type skills or app for the others,
# --namespace NS to share a namespace with your other bundles)
motet bundle init my-bundle && cd my-bundle
# The platform's linter plus the SDK's contract: manifest schema and name,
# names imported from motet_sdk, @motet.tool with a description
motet bundle lint .
# Everything publish would refuse, with Docker and no platform: lint, permissions,
# and for a tools bundle the image built as publish builds it, describe inside it,
# the content key
motet bundle check .
# One call in the bundle's image against a local runtime stand-in (no platform);
# --in-process runs it in your interpreter, --fresh starts with empty state
motet bundle run my_command . --data '{"name": "Ada"}'
# The bundle's own tests (pytest) inside its image; arguments after PATH go to pytest
motet bundle test . -k my_command
# A TypeScript bundle (runtime node26): the same check, run and test; check adds
# tsc --noEmit when it has a tsconfig.json, test runs npm test with its dev dependencies.
# Without Python, uv tool install "motet-sdk[cli]" installs this CLI with its own Python.
# CI: lint, check, run and test take --json and exit non-zero on failure;
# dir-deploy --json names the published bundle_version for deploy install --version,
# and exits non-zero when the publish was refused, failed or produced no bundle
# From local dir: zip and upload (works from any machine)
motet deploy dir-deploy .
# Or from git: server clones repo
motet deploy git-deploy --repo-url https://github.com/org/repo --branch main --path bundles/my-bundle
motet deploy list
```

## Quick reference: I want to…

| Goal | Command |
|------|---------|
| Run the local stack | `motet local up` |
| Local stack with Firecracker worker seats | `motet local mode lima` then `motet local up` (or `--worker-backend firecracker`). On a Mac, Compose runs inside the Lima VM. Start the host agent with `sudo -E` so it inherits `MOTET_FC_GUEST_VAULT_RESOLVE_URL` (`http://<compose host>:8000/api/v1/vault/resolve`); seats get the platform's provider keys from the API over that URL, so the keys go in the Compose stack's environment (`MOTET_XAI_API_KEY` and the rest). Forward Lima `:8000` for Chat Explorer. |
| Chat with the agent | `motet chat --message "…"` (`--stream` prints the reply as it is written) |
| Chat with another agent | `motet chat --message "…" --agent roundtable.facilitator` (`motet agents list` names them). Follow-ups stay with that agent without `--agent`; naming a different agent, or `--new`, starts a new conversation |
| Read a turn from a script | `motet chat --message "…" --json` for the whole answer; add `--stream` for one JSON object a line for every event of the turn. See [Machine-readable output](#machine-readable-output) |
| Chat about your files | `motet chat --message "What does the contract say about notice?"` (the agent searches your files; model: `--provider`, `--model-name`, `--model-profile`) |
| List or run commands | `motet command list` / `motet command run NAME --data '{…}'` (`--json` for the answer alone; a failed command exits 1). The list and `motet command info NAME` print each command's `Open to` level: `members`, `authors` (a workflow step, a turn hook or bundle code) or `internal` (only Motet sends it) |
| List tools | `motet tools list` / `motet tools describe` (`--json`) |
| Start a bundle | `motet bundle init my-bundle` (hosted, with an example command, tool and tests) |
| Import skills | `motet bundle init my-skills --type skills --from https://github.com/org/skills#skills/pdf` (or `--from skills.zip`, or a folder): the folders unchanged, pinned to the commit in `config/source.yaml`; `--network none\|open\|hosts:a,b`, `--ref`, `--json` |
| Check a bundle the way publish will | `motet bundle lint .` then `motet bundle check .` |
| Start a bundle in TypeScript | `npm create motet-bundle my-bundle` ([TypeScript bundles](./typescript-bundles.md)) |
| Lint a bundle on the platform before deploying | `motet deploy validate .` |
| Read the onboarding docs from the terminal | `motet docs search "memory policy"` / `motet docs get sdk-reference` (from the stack at the current API URL, so a running stack is needed) |
| Script the CLI or drive it from an agent | Add `--json`; see [Machine-readable output](#machine-readable-output) |
| Deploy a bundle (zip local dir) | `motet deploy dir-deploy .` (a platform admin adds `--tenant-id acme`, or `--tenant-id '*'` for every organization; `git-deploy` and `bundle hot-deploy` take it too) |
| Deploy a bundle from git | `motet deploy git-deploy --repo-url URL --branch BRANCH --path PATH` |
| See what a tenant may install (each bundle's type, namespace and publisher; a hosted version's runtime, SDK version and interface version) | `motet deploy packages --tenant-id acme` |
| See the namespaces a tenant's bundles use, and their bundles | `motet deploy namespaces --tenant-id acme` |
| Install a published version for a tenant | `motet deploy install my-bundle --tenant-id acme` (add `--publisher vendor` when two publishers offer the name; `--size large` and, for a tools bundle, `--seats 2` choose its seats). A bundle whose `depends_on` names one the tenant does not run is refused, naming it; `--with-deps` installs those first |
| Size an installed package's seats | `motet deploy seats my-bundle` shows the class and seat count it runs on; `--size large`, `--seats 2` or `--platform-choice` change them without a publish (an MCP server's running instances start over on the new class) |
| Publish for other tenants to install (a vendor) | `motet deploy dir-deploy . --available-to globex` (`--available-to '*'` for every tenant; a platform admin adds `--publisher vendor`). An organization that does not exist is refused, naming it. A tenant may publish any package type: a bundle with code (commands or tools) runs hosted, and an `app` or `skills` package is refused only on a stack whose standard workers serve several tenants' bundles. Only the platform names an MCP server's image directly |
| Withdraw a package version (platform admin) | `motet deploy withdraw my-bundle --version <content version> --reason "..." --yes` |
| Uninstall for one tenant | `motet deploy undeploy my-bundle --tenant-id acme --yes` (refused, naming them, while an installed bundle depends on it; `--with-dependents` uninstalls those too, so a product's `app` and `tools` bundles go together) |
| Hot-reload a bundle | `motet bundle hot-deploy .` |
| Log in / check auth | `motet auth login` / `motet auth status` |
| Connect an account to an MCP server (Google, Linear, …) | `motet lockbox connect <service>` / `motet lockbox show <service>` |
| Give agents a token of your own (GitHub) | `printf '%s' "$TOKEN" \| motet lockbox add github` |
| Inspect traces | `motet traces list` / `motet traces show` |
| See what ran and how it ended | `motet audit list --status failed --since 2026-10-18T00:00:00Z` (`--principal-id`, `--command-type`; page with `--cursor`) |
| Cut a person off during an incident | `motet grants disable <principal_id>` (`grants enable` to restore; `grants sign-out <principal_id>` to end what they are signed in with and leave them enabled; `grants revoke <jti>` for one grant). `disable` stops their commands at once and their API requests within 5 seconds. It takes any id, so someone already removed can still be cut off, and warns when no one with that id has signed in to the organization; `disable` and `enable` say when nothing changed. `revoke` does not check the jti: grants are not listed when they are issued |
| Manage vault / MCP | `motet vault list` / `motet vault mcp-servers` |
| See which of an MCP server's variables are set for you, and by which credential (never a value) | `motet vault mcp-env --server <id>` |
| See MCP service health, restart one | `motet mcp list` / `motet mcp restart <service_id>` |
| Add your organization's own MCP server, review its tools | `motet mcp server add <id> --url <url>` (or `--image <name@sha256:...> --command <program>`) / `motet mcp server review <id>` |
| See the services your lockbox lists (ones you have, or that something installed asks for) and the others you can add | `motet lockbox list` |
| Manage workers | `motet workers health` / `motet workers readiness` |
| Inspect stack Motet versions | `motet version` (`motet --version` is the local package only) |
| Connect your machine as a device | `motet device connect` — [details](./connect-your-machine-as-a-device.md) |
| List schedules | `motet schedules list` (runs as count/max and the end time) |
| Create a schedule that stops on its own | `motet schedules create --command-type core.model_list --schedule-type recurring --interval-seconds 3600 --max-executions 24 --until 2026-12-31T00:00:00Z` |
| Manage surfaces catalog | `motet surfaces list` / `create` / `delete` |
| List, cancel or watch tasks | `motet tasks live` / `motet tasks cancel <task_id>` (`--include-cancelled` on live) / `motet tasks watch <task_id>` (frames to the end; `--after <entry id>` resumes) / `motet tasks result <task_id>` |
| Configure CLI | `motet setup set` / `motet setup show` |
| Give a coding agent the motet skill | `motet setup skill` (`~/.claude/skills/motet/`) or `motet setup skill --project .` (`./.claude/skills/motet/`) |

## Local development

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **local** | Manage the local distributed Docker stack (API, workers, dependencies on one machine). | `up`, `down`, `restart`, `recreate`, `status`, `logs`, `doctor`, `manage`, `mode` |

## Devices (`device`)

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **device** | Connect this machine to your organization as a **device**: `connect` does it in one step (sign in if needed, register, start; `--at-login` starts it at each login); or step by step: register it (its key is made here), choose what it shares and turns on (with `--exec-deny PATTERN` for commands it refuses itself and `--exec-escalation` for commands you approve to run outside its sandbox), and run the device runtime (`motet-device`) that links it to your organization's agents. `rules` keeps your own command rules for a device on the platform: a pattern (`git push *`) and allow, ask or deny. | `connect`, `register`, `configure`, `start`, `stop`, `status`, `logs`, `list`, `revoke`, `rules ls\|add <pattern> allow\|ask\|deny\|rm <rule_id>` (`--device`, `--profile`) |

Conceptual overview: [Worker System & Routing](./worker-system-routing.md#devices). Setup walkthrough: [Connect your machine as a device](./connect-your-machine-as-a-device.md).

## Deployment & bundles

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **bundle** | Bundle developer experience, with no platform: `init` scaffolds a hosted bundle; `lint` runs the platform's linter and the SDK's contract checks; `check` adds permissions, hosted, the image build, describe and the content key; `run` makes one call against a local runtime stand-in; `test` runs the bundle's pytest in its image; `secrets` sets an installed bundle's values; `hot-deploy` syncs into the local stack's workers. | `init`, `lint`, `check`, `run`, `test`, `secrets list\|set\|clear`, `hot-deploy` |
| **deploy** | Bundle deployment (POST/GET /api/v1/deploy). | `git-deploy`, `dir-deploy`, `list`, `packages`, `namespaces`, `install`, `withdraw`, `status`, `validate`, `propagate`, `schedules`, `seats`, `rollback`, `undeploy`, `history` |

## Sign-in & identity

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **auth** | Sign the CLI in to an API URL and manage that sign-in. | `login`, `store-token`, `token`, `check`, `logout`, `status` |
| **identity** | Current principal and tenant (API: /api/v1/identity). | `me`, `tenant`, `grants` |
| **org** | The organization commands act in (`X-Motet-Organization`): your organizations, and the default for this API URL's stored sign-in. | `list`, `use ORG`, `use --clear`; root `--org ORG` |
| **lockbox** | Your lockbox: the accounts and tokens agents and tools use for you (API: /api/v1/lockbox; the sign-in flow is /api/v1/oauth). `connect` signs in to a service in your browser and waits for the callback; `add` saves a token read from standard input, never an argument; no command prints a value. The lockbox is a person's own entries (the accounts they signed in to and the tokens they pasted, each with where it is used and what may use it, its value never returned); the vault is the raw store beneath it, an organization's and the platform's rows by id. | `list` (`--json`), `show <entry>` (`--json`), `connect <service>` (`--this-project`, `--no-browser`, `--no-wait`, `--timeout`), `add <entry>` (`--this-project`, `--allow <server>`, `--json`), `allow <entry> <server>` (`--off`), `refresh <service>`, `remove <entry>` (`--scope project\|organization`, `--yes`); `org list` (`--tenant-id`, `--json`), `org add <entry>` (`--this-project`), `org check <entry>`, `org use <entry> <server>` (`--off`), `org share <entry> <principal>` (`--stop`), `org remove <entry>` (`--scope`, `--yes`): the organization's own entries, for its admins |
| **service-account** | Manage service account tokens for automation. `create --scope` says what the token reaches: `deploy` (the default), `api`, `cost` (the cost reads only) or `erase` (deleting all of a person's data only, with `--roles tenant-admin`). `create` also binds OpenAI-compatible API policy via `--facade-mode` and `--allowed-models`. | `create`, `list`, `revoke` |

API commands authenticate with the first of: `MOTET_JWT_TOKEN`, `MOTET_SERVICE_ACCOUNT_TOKEN`, or the sign-in stored for the command's `--api-url` by `auth login` / `store-token` (`~/.motet/credentials.json`). With no token, the CLI uses dev header auth only when `MOTET_TENANT_ID` is set (`MOTET_PRINCIPAL_ID` defaults to `cli-user`). Otherwise the command fails ("Not signed in to <url>") and names these options. With any credential, `MOTET_PROJECT_ID` sends `X-Project-Id`, the project the request works in; without it the API uses the token's project, else `default`.

**Organizations.** One sign-in serves every organization you belong to; each request names the one it acts in with `X-Motet-Organization`. The CLI sends the root `--org ORG` (`motet --org demo-org memories list`), else `MOTET_ORGANIZATION`, else, with the stored sign-in, the default `org use` stored for that API URL. With one organization nothing is needed. With several and none named the API answers 400 `organization_required`, and the CLI says how to choose. `org list` shows your organizations (the one in use marked `*`); `org use acme` stores the default after checking you belong to it; `auth login` and `auth status` say which one commands act in. A service account or API key belongs to one organization.

```bash
motet org list
motet org use acme
motet --org demo-org conversations list
```

**One sign-in per API URL.** Sign-ins are stored per API base URL, normalized to `scheme://host[:port]` (lower case, default ports 80 and 443 dropped, no trailing slash), so a local stack and a hosted one stay signed in side by side. `auth status` shows the sign-in for the `--api-url` in use (and lists the other URLs you are signed in to); `auth logout` signs out of that URL only; `auth store-token` stores for that URL.

```bash
motet auth login                                          # the default URL (motet setup / MOTET_API_URL)
motet auth login --api-url https://motet.example.com      # a hosted stack, kept beside the local one
motet auth login --device --api-url https://motet.example.com   # no browser here: enter a code on any device
motet auth status --api-url https://motet.example.com
motet auth logout --api-url https://motet.example.com     # the local sign-in stays
export MOTET_JWT_TOKEN=$(motet auth token)                # the stored token for curl (refreshed if expired)
```

**Signing in.** `auth login` opens the browser and receives the sign-in itself: it listens on `127.0.0.1` on a random port, the API sends the browser there with a one-time code after you sign in, and the CLI redeems the code (with a secret only it holds) for the token and a refresh handle, stores both and prints `Signed in to <url> as <principal>`. The token never appears in a URL or the browser. `--force-login` always shows the identity provider's form (to sign in as someone else), `--no-browser` prints the URL instead of opening it, and `--timeout` (default 300 s) bounds the wait. When there is no browser on the CLI's machine (SSH, a coding agent), `auth login --device` prints a page and a code: the person opens the page on any device, enters the code and signs in, and the CLI, which polls meanwhile, stores the sign-in as `login` does. The code lives 10 minutes; a person can be talked into entering someone else's code, so enter only a code you started, and check the account `Signed in … as` names. CI does not sign in as a person: it uses a `deploy` service account. `store-token TOKEN` (or `--stdin`) stores a token you already have; it is not renewed and works until it expires.

**Staying signed in.** When a request with a stored sign-in answers 401 for an expired token, the CLI sends its stored refresh handle to `POST /api/v1/auth/refresh` once, stores the new token and the new handle, and sends the request once more. The handle works once; two `motet` processes take turns on the credentials file, so they never send the same one. If the refresh is refused, the command fails with `Your sign-in to <url> has expired: run motet auth login --api-url <url>` (error kind `auth`, exit 1); it never retries in a loop. A refresh that cannot reach the API or answers 5xx fails as a connection or API error instead. Tokens from `MOTET_JWT_TOKEN` and service-account tokens are never refreshed. The identity provider's session limits still apply: a sign-in stops refreshing after 30 minutes without use or 10 hours in all. `auth logout` renews an expired sign-in first, so the server ends it.

## Running an organization

The groups an organization's admin uses are on [CLI reference for admins](./cli-for-admins.md): `people`, `identity-providers`, `services`, `grants`, `tool-policy`, `approvals`, `action-record`, `checks`, `cases`, `support`, `privacy`, `health`, `providers`, `model-endpoints` and `tenants`. Their subcommands are also in [All groups](#all-groups-alphabetical).

## Agent, commands & tools

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **chat** | Single command: chat with the agent. `--stream` prints the reply's text as it arrives, and another agent's reply in the same turn (an invited or spawned agent) whole, headed `[agent-id]`, when that agent finishes; `--json` prints the whole answer, or with `--stream` every event of the turn, one JSON object a line. `--agent` names the agent; a conversation stays with the agent it started with. | `--message`, `--agent`, `--stream`, `--json`, `--new`, `--provider`, `--model-name`, `--model-profile`, `--api-url` |
| **agents** | Agents visible to the current principal (API: /api/v1/agents); `surfaces` sets an agent's surface allow-list in the tenant (tenant admin). | `list`, `surfaces <id> --allow <surface>…\|--all\|--clear` |
| **command** | Commands API: list, info, run (commands are deployed via bundles). | `list`, `info`, `run` |
| **models** | List models (no subcommand), and the organization's model profile. See [Supported models](./supported-models.md). | `--provider`, `--api-url`, `--json`; `profile get [name]`, `profile set [name] --file FILE\|-\|JSON` (an organization's admin) |
| **skills** | Installed Agent Skills (API: /api/v1/skills). | `list` |
| **tools** | Tools/MCP utilities. `call` exits 1 when the tool reports an error. | `list`, `describe`, `call` |
| **workflows** | Workflow management (API: /api/v1/workflows). Templates via `list`/`validate`/`register`/`share`/`export`/`unregister`/`execute` (a registered workflow is yours until `share` shares it with its project); checkpointed runs via `runs`. | `list`, `validate`, `register`, `share`, `export`, `unregister`, `execute`, `runs list\|get\|watch\|pause\|cancel\|resume` |
| **tasks** | Tasks (API: /api/v1/tasks). List in-flight work, request cooperative cancel for a task tree, watch a task's stream to its end, read a finished task's result. | `live`, `get`, `cancel`, `watch`, `result` |
| **logs** | Seat logs (API: /api/v1/logs): a hosted bundle's own output, MCP server stderr, workspace commands and seat lifecycle, oldest first. | one command: `--since`, `--until`, `--tenant-id`, `--seat`, `--role`, `--source`, `--command`, `--channel`, `--follow`, `--json` |

## Conversations & memory

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **conversations** | Manage conversations (API: /api/v1/conversations); for admins, every person's conversations without titles and reading, exporting or deleting one inside a case or with a reason (recorded). | `list`, `get`, `clear`, `rename`, `delete`, `people [--owner]`, `admin-open <id> [--reason] [--export]`, `admin-delete <id> [--reason]` |
| **surfaces** | Your organization's surfaces catalog (API: /api/v1/surfaces); `--tenant-id` names another (platform role). Mutations need the organization's admin. | `list`, `get`, `create`, `update`, `delete` |
| **memories** | Your facts, and for tenant admins people's facts, project facts and the memory policy (API: /api/v1/memories). `forget-chat` stops extraction from one chat. | `list`, `search`, `search --conversations`, `remember`, `edit`, `confirm`, `forget`, `forget-chat <conversation>`, `admin summary`, `admin person`, `admin view`, `admin export`, `admin forget-person`, `admin project list\|remember\|forget\|approve\|reject\|forget-bundle`, `admin policy show\|set` |
| **artifacts** | Artifact storage management (API: /api/v1/artifacts); `search` queries the indexed chunks. | `ls`, `search <q>`, `put`, `get`, `rm`, `rm-all`, `rm-chat-files` (every file your chats made), `rm-files` (every file in your Files panel), `info`, `metadata`, `indexing-status`, `reindex`, `reindex-task`, `indexing-policy`, `strategies`, `plan`, `files` (yours and the project's shared files), `share <id> [--stop]`, `people [--q] [--owner]` (admins: every upload by name and owner; totals when admin data access is off), `open <id> [--reason]` and `admin-rm <id> [--reason]` (admins: another person's file inside a case or with a reason, recorded). `ls`, `rm` and `rm-all` act on your own artifacts. |

## Observability & debug

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **traces** | The stack's traces (API: /api/v1/debug/traces.json and /traces/{id}.json; `watch` reads /api/v1/events). | `list`, `show`, `watch`, `replay` |
| **events** | Event stream and stats (API: /api/v1/events). | `stream`, `stats` |
| **audit** | The command audit record (API: /api/v1/audit): your commands, a tenant's for its admin, any tenant (or every tenant) for the platform. `list` filters by principal, command type, status, conversation, task and time and prints the next page's cursor; `principals` finds people to filter by; `tasks` lists recent tasks one row each (last 24 hours by default; `--started-by core.agent_turn` keeps the tasks one command type started) and `task <id>` prints one task's commands in order with the tool, workflow or model each acted on. Metadata only, on every stack. `content <command_id>` prints one command's inputs and result through the access check: yours, or another person's inside a case or with `--reason`. | `list`, `principals [q]`, `tasks`, `task <task_id>`, `content <command_id> [--reason]` (`--tenant-id`, `--json`) |
| **handlers** | A tenant's bundle event handlers and their deliveries (API: /api/v1/handlers; tenant or platform admin). | `list`, `get`, `pause`, `resume`, `replay` |
| **webhooks** | A tenant's webhook sources (API: /api/v1/webhooks; tenant or platform admin); `send` signs and posts a test body to a generic source. | `list`, `create`, `rotate`, `enable`, `disable`, `delete`, `send` |
| **cost** | Cost tracking, budget and seat time (API: /api/v1/cost). | `summary`, `summary-by-principal`, `people`, `usage`, `conversation <id>`, `budget`, `budget-set`, `events`, `seats` |
| **debug** | Debug API, served only by a developer stack in debug mode: one command's data and result, routing statistics, traces. A task's flow is `audit task`. | `command`, `routing-stats`, `traces list`, `trace` |
| **docs** | The developer onboarding docs this stack serves (API: /api/v1/developer-docs). | `list`, `search <q>`, `get <id> [--out FILE]` (`--json`) |
| **mcp** | Organizations' MCP servers and their state: running, not_started (a server's seat starts on its first call), failed (its last start did not succeed) or disabled (API: /api/v1/mcp/servers); `restart` ends a server's running seats, `disable` and `enable` turn it off and on for its organization, and all three need the platform role. `--tenant-id` names the organization; omitted, the CLI takes the one `mcp list` shows the server for. `mcp server` is the organization's own servers, by URL or from an image (API: /api/v1/mcp/tenant-servers, tenant-admin): check a URL, add one (sign-in, review, turn on; an image server is listed from a draft, which takes minutes), list, show, review again, replace a key, remove. `mcp gallery` is the servers it installs from their publishers (API: /api/v1/mcp/gallery, tenant-admin): list, install or review an update with your review, remove. | `list` (`--tenant-id`, `--json`), `restart <id>`, `enable <id>`, `disable <id>` (`--tenant-id`); `server check <url>`, `server add <id> --url` (`--key`/`--key-stdin`, `--key-header`, `--scope organization\|project\|person`, `--per-conversation`, `--client-id`, `--on`/`--off`/`--approve`/`--no-rule`, `--trust-changes`/`--no-trust-changes`, `--yes`) or `server add <id> --image <name@sha256:...\|name:tag> --command <program>` (a tag is pinned to its digest and its image's program taken when `--command` is omitted; `--arg`, `--env NAME=value`, `--key-env`, `--size`), `server import <server.json>` (`--choice`, `--id`), `server list`, `server show <id>`, `server review <id>` (`--trust-changes`/`--no-trust-changes`: whether the organization trusts the server to change its tools while it runs), `server key <id>`, `server remove <id> --yes` (`--tenant-id`, `--json`); `gallery list`, `gallery add <id>` (`--scope`, `--per-conversation`, `--on`/`--off`/`--approve`/`--no-rule`, `--trust-changes`/`--no-trust-changes`, `--yes`), `gallery remove <id> --yes` |

`motet docs` reads the docs from the stack at the current API URL (`http://localhost:8000`, the local stack, unless `--api-url`, `MOTET_API_URL` or `motet setup set` names another), so the pages match the runtime you deploy to. The stack must be running.

## Configuration & infrastructure

| Group | Description | Subcommands |
|-------|-------------|-------------|
| **setup** | Configure the CLI (~/.motet/config.json) and install the motet agent skill. | `set`, `show`, `skill` |
| **vault** | Manage vault credentials and MCP (API: /api/v1/vault). | `list`, `get`, `store`, `retrieve`, `delete`, `mcp-env`, `mcp-servers`, `health`, `stats`, `metrics` |
| **workers** | Manage workers (API: /api/v1/workers). Admin actions require the platform role (`motet-admin` in `operator`). `own-workspace` manages your own workspaces, kept beyond any one conversation, and attaches one to a conversation of yours. `keep-awake start <conversation> 1h\|4h\|8h\|until_finished`, `status` and `stop` keep one of your conversation's workspaces running while the rest of the organization sleeps; `keep-awake list` and `end <seat_id>` are the organization's admin's. | `readiness`, `health`, `managers`, `skill-workspaces`, `conversation-workspaces`, `reset-workspace`, `keep-awake start\|status\|stop\|list\|end`, `own-workspace list\|create\|get\|update\|reset\|delete\|attach\|detach`, `claim`, `ensure-seat`, `terminate`, `start`, `stop`, `restart`, `terminate-unhealthy`, `termination-history` |
| **seats** | Seats: the registry's intent joined with each host's last observation and each seat's live state, and the platform workers (API: /api/v1/seats; admin; a tenant admin runs `tenant` and `ensure` for their own organization). `release` takes a tenant (to zero or `--keep N`; `--include-valkey` then puts its own Valkey to sleep) or one seat by id. | `list`, `get`, `tenant`, `ensure`, `drain`, `move`, `release`, `hosts`, `host-add`, `host-state`, `snapshots`, `platform` |
| **version** | Inspect Motet product versions on the running stack (API, workers, configured siblings via /api/v1/version). Distinct from `motet --version`. | *(no subcommands)* |
| **schedules** | Manage scheduled commands (API: /api/v1/schedules). | `list`, `command-types`, `stats`, `get`, `create`, `cancel`, `delete`, `suspend`, `resume` |

## Machine-readable output

Every command keeps one contract, so scripts, CI and coding agents can rely
on it:

- **Exit codes**: `0` success; `1` a failure (an API error, an unreachable
  API, input the command could not use, a tool or command whose answer
  reports an error, a lint or check that failed); `2` a usage error (an
  unknown command or option).
- **`--json`**: every command that lists or describes something takes it and
  prints one JSON document on stdout: the API's answer, or the command's
  report (`bundle lint`, `check`, `run`, `test`).
- **Failures under `--json`** print, on stdout:

  ```json
  {"ok": false, "error": {"kind": "connection", "message": "Could not connect to the API at https://motet.example.com: connection refused", "hint": "Make sure the API server is running, or set --api-url / MOTET_API_URL (motet setup show prints the current one)."}}
  ```

  `kind` is `api` (with the HTTP `status`, and the API's error body in
  `details`: its stable `code`, such as `command_failed` for a command that
  raised, and `retryable`), `connection`, `input`, `auth`, `not_found`,
  `tool` (the tool's answer in `details`), `usage`, or `error` (anything
  else). `hint` says what to try next. Without `--json`
  the same failure prints `Error: …` on stderr; set `MOTET_CLI_TRACEBACK=1`
  to see the traceback of an unexpected one.
- **A streamed turn under `--json`** (`motet chat --stream --json`) is the
  one output that is not a single document: it prints one JSON object a
  line, as each event of the turn arrives.

  ```json
  {"id": "1733850000000-0", "event": "token", "data": {"t": "Hello", "agent_id": "core.default"}}
  ```

  `event` and `data` are the event's name and fields as the
  [Chat stream reference](./chat-stream-reference.md) lists them, with
  nothing left out; `id` is there when the event has one. A turn that
  fails prints its `error` event like any other, then the failure
  document above as the last line, and exits `1`.

  ```bash
  motet chat --message "What time is it in Lisbon?" --stream --json \
    | jq -r 'select(.event == "tool_execution_started").data.tool_name'
  ```

`pip install "motet-sdk[cli]"` also installs an agent skill for coding agents, in the Agent Skills format (`SKILL.md` and `references/`). It teaches this contract, sign-in, the local stack and the bundle loop. `motet setup skill` copies it to `~/.claude/skills/motet/`; `--project DIR` copies it to `DIR/.claude/skills/motet/` instead. It will not replace a folder that is already there unless you pass `--force`, and takes `--json`:

```bash
motet setup skill --project . --json
```

```bash
motet tools list --json | jq 'keys'
motet command run my-bundle.hello --data '{"name": "Ada"}' --json | jq '.result.data'
motet bundle check . --json | jq '.ok'
```

## All groups (alphabetical)

For quick scanning, all top-level groups in alphabetical order. For option-level details, run `motet <group> --help`; for nested debug groups, `motet debug <group> --help`.

| Group | Subcommands |
|-------|-------------|
| **agents** | `list`, `surfaces <id> --allow <surface>…\|--all\|--clear` (`--tenant-id`, `--json`) |
| **artifacts** | `ls`, `search <q>`, `put`, `get`, `rm`, `rm-all`, `rm-chat-files` (every file your chats made), `rm-files` (every file in your Files panel), `info`, `metadata`, `indexing-status`, `reindex`, `reindex-task`, `indexing-policy`, `strategies`, `plan`, `files` (yours and the project's shared files), `share <id> [--stop]`, `people [--q] [--owner]` (admins: every upload by name and owner; totals when admin data access is off), `open <id> [--reason]` and `admin-rm <id> [--reason]` (admins: another person's file inside a case or with a reason, recorded). `ls`, `rm` and `rm-all` act on your own artifacts. |
| **audit** | `list`, `principals [q]`, `tasks`, `task <task_id>`, `content <command_id>` (`--reason`, `--principal-id`, `--command-type`, `--status`, `--conversation-id`, `--task-id`, `--started-by`, `--since`, `--until`, `--limit`, `--cursor`, `--tenant-id`, `--json`) |
| **cases** | `ls [--person]`, `open --name --reason --person…\|--project [--days]`, `show <id>`, `search <id> <query> [--kind files\|conversations]`, `renew <id> --days`, `diagnostics <id> --hours`, `end-diagnostics <id>`, `close <id>` (`--diagnostics-hours`, `--no-access`, `--tenant-id`, `--project-id`, `--json`) |
| **model-endpoints** | `list`, `set <name> --file`, `remove <name>` (`--tenant`) |
| **support** | `preview <conversation_id>`, `send <conversation_id> --turn [--scope] [--file…] [-m]`, `ls [--mine]`, `show <id>`, `withdraw <id>`, `close <id>` (`--json`) |
| **tool-policy** | `ls`, `add <tool> <effect> [--command] [--project] [--agent] [--note]`, `rm <rule_id>`, `notice`, `provider-tools`, `provider-tools-set <mode>`, `provider-tools-rm <setting_id>` (`--tenant-id`, `--json`) |
| **approvals** | `ls [--mine] [--status]`, `show <id>`, `approve <id> [--edit…] [--always-allow] [--note]`, `reject <id> [--note]`, `metrics [--days]`, `approvers`, `assign <principal_id>`, `unassign <grant_id>` (`--json`) |
| **action-record** | `scopes`, `on [--project] [--agent] [--days]`, `off <scope_id>`, `reviewers`, `assign <principal_id>`, `unassign <grant_id>`, `ls [--mine] [--person] [--agent]`, `open <entry_id> [--reason]` (`--json`) |
| **checks** | `ls`, `set <check> <mode> [--project] [--agent]`, `rm <setting_id>`, `flags [--person] [--check]` (`--json`) |
| **auth** | `login`, `store-token`, `token`, `check`, `logout`, `status` |
| **bundle** | `init`, `lint`, `check`, `run`, `test`, `secrets list\|set\|clear\|delete-credential`, `hot-deploy` |
| **chat** | `--message`, `--agent`, `--stream`, `--json`, `--new`, `--provider`, `--model-name`, `--model-profile`, `--api-url` |
| **command** | `list`, `info`, `run` |
| **conversations** | `list`, `get`, `clear`, `rename`, `delete`, `people [--owner]`, `admin-open <id> [--reason] [--export]`, `admin-delete <id> [--reason]` (`--tenant-id`, `--project-id`) |
| **cost** | `summary`, `summary-by-principal`, `people` (`--from`, `--to`, `--provider`, `--principal-id`, `--limit`, `--all`, `--json`), `usage`, `conversation <id>`, `budget`, `budget-set`, `events`, `seats` (`--days`, `--start`, `--tenant-id`, `--json`) |
| **debug** | `command`, `routing-stats`, `traces list`, `trace` |
| **deploy** | `git-deploy`, `dir-deploy`, `list`, `packages`, `namespaces`, `install`, `withdraw`, `status`, `validate [DIR]`, `propagate`, `schedules`, `seats`, `rollback`, `undeploy`, `history` |
| **docs** | `list`, `search <q>`, `get <id> [--out FILE]` (`--json`) |
| **device** | `connect`, `register`, `configure`, `start`, `stop`, `status`, `logs`, `list`, `revoke`, `rules ls\|add\|rm` |
| **events** | `stream`, `stats` |
| **grants** | `disable <principal_id>`, `enable <principal_id>`, `sign-out <principal_id>`, `disabled`, `revoke <jti>` (`--tenant-id`, `--json` on `disabled`) |
| **health** | (no subcommand), `agents`, `connections`, `devices` (`--hours`, `--tenant-id`, `--json`) |
| **handlers** | `list`, `get <id>`, `pause <id>`, `resume <id>`, `replay <id> [--batch <id>]` (`--tenant-id`, `--json`) |
| **identity** | `me`, `tenant`, `grants` |
| **org** | `list`, `use ORG`, `use --clear` |
| **local** | `up`, `down`, `restart`, `recreate`, `status`, `logs`, `doctor`, `manage`, `mode` |
| **mcp** | `list`, `restart <id>`, `enable <id>`, `disable <id>` (`--tenant-id`; `--json` on list); `server check\|add\|import\|list\|show\|review\|key\|remove`; `gallery list\|add\|remove` |
| **memories** | `list`, `search`, `search --conversations`, `remember`, `edit`, `confirm`, `forget`, `forget-chat <conversation>`, `admin summary`, `admin person`, `admin view`, `admin export`, `admin forget-person`, `admin project list\|remember\|forget\|approve\|reject\|forget-bundle`, `admin policy show\|set` |
| **models** | `--provider`, `--api-url`, `--json`; `profile get [name]`, `profile set [name] --file` |
| **lockbox** | `list`, `show <entry>` (`--json`), `connect <service>` (`--this-project`, `--no-browser`, `--no-wait`, `--timeout`), `add <entry>` (`--this-project`, `--allow <server>`), `allow <entry> <server>` (`--off`), `refresh <service>`, `remove <entry>` (`--scope`, `--yes`), `org list`, `org add <entry>`, `org check <entry>`, `org use <entry> <server>`, `org share <entry> <principal>`, `org remove <entry>` |
| **identity-providers** | `list`, `add <id>`, `update <id>`, `people <id>`, `disable <id>`, `enable <id>`, `delete <id>` (`--tenant-id`, `--json` on `list` and `people`) |
| **people** | `--admins`, `--approvers`, `--reviewers`, `--tenant-id`, `--json`, `grant`, `revoke`, `remove`, `restore`, `invite`, `invitations`, `resend`, `cancel`, `services` |
| **privacy** | `notice`, `retention`, `delete-person <id> --reason` (`--tenant-id`, `--project-id`, `--json`) |
| **providers** | `list`, `summary`, `set`, `remove`, `test`, `policy show\|set\|clear` |
| **schedules** | `list`, `command-types`, `stats`, `get`, `create`, `cancel`, `delete`, `suspend`, `resume` |
| **seats** | `list`, `get`, `tenant`, `ensure`, `drain`, `move`, `release`, `hosts`, `host-add`, `host-state`, `snapshots`, `platform` |
| **services** | `--tenant-id`, `--json`, `narrow SERVICE [--not-offered] [--read-only] [--not-for-agent-code] [--not-for-skills]`, `add`, `change SERVICE`, `add-sign-in`, `change-sign-in SERVICE`, `remove SERVICE [--yes]` |
| **service-account** | `create`, `list`, `revoke` |
| **setup** | `set`, `show`, `skill` |
| **skills** | `list` |
| **surfaces** | `list`, `get`, `create`, `update`, `delete` |
| **tasks** | `live`, `get`, `cancel`, `watch` (`--after`), `result` |
| **logs** | `--since 15m`, `--until`, `--tenant-id`, `--seat`, `--role`, `--source`, `--command`, `--channel operator` (platform admins, with `--tenant-id`), `--follow` (the window, then new lines from the seats' hosts every 2 s), `--json` |
| **tenants** | `list`, `get`, `create`, `update`, `delete`, `admin-data-access <tenant> with_reason\|off --reason`, `workspace-storage <tenant> <gib>`, `seat-budget <tenant> [<gib>]`, `schedule-limits <tenant> [--per-person N] [--per-organization N]`, `plans`, `plan <tenant> [--tier] [--seat-budget-gib] [--max-size-class] [--max-package-seats] [--schedules-per-person] [--schedules-per-organization]`, `workspace-retire-max <tenant> <days>`, `audit-retention <tenant> <days>`, `keep-awake <tenant> --on\|--off [--cap-hours N]`, `rotate-key <tenant> --reason [--emergency] [--timeout-seconds N]`, `ensure-defaults`, `projects list\|get\|create\|update\|delete`, `domain list\|get\|provision\|delete` |
| **tools** | `list`, `describe`, `call` |
| **traces** | `list`, `show`, `watch`, `replay` |
| **vault** | `list`, `get`, `store`, `retrieve`, `delete`, `mcp-env --server <id>` (`--json`; names, set or missing, and which credential fills each; no value), `mcp-servers`, `health`, `stats`, `metrics` |
| **version** | *(no subcommands — GET /api/v1/version)* |
| **webhooks** | `list`, `create <name> --kind github\|stripe\|generic [--secret]`, `rotate <name>`, `enable`/`disable <name>`, `delete <name> --yes`, `send <name> --tenant-id --secret --type --data` |
| **workers** | `readiness`, `health`, `managers`, `skill-workspaces`, `conversation-workspaces`, `reset-workspace`, `keep-awake start\|status\|stop\|list\|end`, `own-workspace list\|create\|get\|update\|reset\|delete\|attach\|detach`, `image-stacks`, `claim`, `ensure-seat`, `terminate`, `start`, `stop`, `restart`, `terminate-unhealthy`, `termination-history` |
| **workflows** | `list`, `validate`, `register`, `share`, `export`, `unregister`, `execute`, `runs list\|get\|watch\|pause\|cancel\|resume` |

## Where to go next

- [CLI reference for admins](./cli-for-admins.md): the groups that govern an organization
- [Quick Start Guide](./quick-start-guide.md): a local stack and a first chat
- [Local Development Setup](./local-development-setup.md): the local stack in detail, and devices
- [Your first bundle](./your-first-bundle.md): the bundle loop these commands serve
