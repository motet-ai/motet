# Command groups

Each group's subcommands and options are in `motet <group> --help`. This page only says where to look.

## Set up and sign in

| Group | For |
|-------|-----|
| `setup` | The default API URL (`set`, `show`); `skill` installs this skill |
| `auth` | Sign in to an API URL: `login`, `status`, `token`, `store-token`, `logout`, `check` |
| `org` | The organization commands act in: `list`, `use` (root option `--org ORG`) |
| `identity` | Who you are on the stack: `me`, `tenant`, `grants` |
| `version` | Versions running on the stack (`motet --version` is the local CLI) |

## Build and ship bundles

| Group | For |
|-------|-----|
| `bundle` | `init`, `lint`, `check`, `run`, `test` (no stack), `secrets`, `hot-deploy` |
| `deploy` | Publish and install: `dir-deploy`, `git-deploy`, `validate`, `install`, `list`, `status`, `history`, `rollback`, `undeploy`, `packages`, `namespaces`, `withdraw`, `propagate`, `schedules` |
| `local` | The local Docker stack: `up`, `down`, `status`, `doctor`, `logs`, `restart`, `recreate`, `mode`, `manage` |

## Use the stack

| Group | For |
|-------|-----|
| `chat` | Talk to the agent (one command; text, `--json` for the whole answer, `--stream --json` for the turn's events as JSON lines) |
| `command` | Registered command types: `list`, `info`, `run` |
| `tools` | Tools: `list`, `describe`, `call` |
| `agents` | Agents you can see |
| `skills` | Installed Agent Skills (a runtime feature of bundles) |
| `workflows` | Workflow templates and runs |
| `schedules` | Scheduled commands |
| `tasks` | In-flight tasks: `live`, `get`, `watch`, `result`, `cancel` |
| `conversations` | Your conversations |
| `memories` | Remembered facts |
| `artifacts` | Stored files and their indexing |
| `models` | Available models and the model profile |
| `docs` | The developer docs this stack serves: `list`, `search`, `get` |
| `oauth` | Accounts connected to MCP servers and other providers |
| `device` | Connect this machine to the organization as a device |

## Look into what happened

| Group | For |
|-------|-----|
| `audit` | What ran and how it ended: `list`, `tasks`, `task`, `content` |
| `logs` | Seat logs: bundle output, MCP server stderr, workspace commands |
| `traces` | Traces |
| `events` | The event stream and its stats |
| `cost` | Cost, budget and seat time |
| `health` | How an organization's agents and runs are doing |
| `debug` | A developer stack's debug API |

## Administer an organization or the platform

Commands in these groups change who can do what, or what runs. Confirm with the person before any write.

`tenants`, `providers`, `vault`, `mcp`, `tool-policy`, `approvals`, `checks`, `grants`, `people`, `privacy`, `cases`, `support`, `action-record`, `surfaces`, `handlers`, `webhooks`, `service-account`, `workers`, `seats`.
