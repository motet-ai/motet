---
name: motet
description: Drive Motet from the terminal with the motet CLI. Use when the task involves a Motet stack or Motet bundle - signing in to a Motet API, starting or checking the local Motet stack, scaffolding, linting, checking, running, testing, publishing or installing a bundle, running a command or tool on a stack, chatting with a Motet agent, or reading Motet's developer docs. Covers the --json output contract (exit codes and the JSON error document) so results can be parsed reliably.
license: Apache-2.0
compatibility: Needs the motet command (pip install "motet-sdk[cli]"). The bundle loop needs Docker; the local stack needs Docker Compose; every other group needs a reachable Motet API.
---

# Driving Motet with the `motet` CLI

`motet` is one command with groups (`motet <group> <subcommand>`). The bundle loop (`bundle init`, `lint`, `check`, `run`, `test`) needs only the SDK and Docker. Every other group talks to a Motet stack over its API.

## Find commands, don't guess them

```bash
motet --help                 # every group
motet <group> --help         # a group's subcommands
motet <group> <sub> --help   # a subcommand's options and arguments
motet docs search "memory policy"     # the stack's developer docs, by words
motet docs get sdk-reference       # one doc's markdown
```

`motet docs` reads the docs from the stack at the current API URL (the local stack at `http://localhost:8000` unless you set another, see [Which stack](#which-stack-api-url-and-sign-in)), so they match the runtime you deploy to. The stack must be running; `--help` works without one.

Read `--help` before using a subcommand or option you have not seen in this session. An unknown command or option exits 2. [references/commands.md](references/commands.md) lists the groups.

## The output contract

Every command keeps the same contract. Branch on it. Don't scrape human text.

- **Exit code**: `0` success, `1` failure (API error, unreachable API, bad input, a failed lint, check or tool call), `2` usage error (unknown command or option).
- **`--json`**: a command that lists, describes or reports something takes `--json` and prints exactly one JSON document on stdout.
- **Failure under `--json`**: stdout is

  ```json
  {"ok": false, "error": {"kind": "connection", "message": "...", "hint": "..."}}
  ```

  `kind` is one of `api` (with HTTP `status`, and the API's error body in `details`, including its `code` and `retryable`), `connection`, `input`, `auth`, `not_found`, `tool` (the tool's answer in `details`), `usage`, or `error`. Act on `hint`: it names the next command to run.
- Without `--json`, a failure prints `Error: ...` on stderr.

Rules:

1. Add `--json` whenever `--help` lists it. Parse stdout as JSON. Check the exit code first.
2. Some commands have no `--json`: `auth login`, `auth token`, `local up/down/status/doctor/logs`, `tasks watch`. (`bundle init` takes `--json` only with `--from`.) Passing it is a usage error (exit 2). Read their text output instead.
3. The `bundle lint/check/run/test` reports are their own JSON documents, not the error document. See [references/bundle-loop.md](references/bundle-loop.md).
4. On `kind: "connection"`, check the stack is up (`motet local status`) and the API URL (`motet setup show --json`). On a sign-in error, see below. Don't retry in a loop.

## Which stack: API URL and sign-in

Commands act on one API URL, chosen in this order: `--api-url`, then `MOTET_API_URL`, then `motet setup set --api-url URL`, then `http://localhost:8000`.

```bash
motet setup show --json                  # the effective API URL and where it came from
motet auth status --json                 # who the CLI acts as there; exits 1 when not accepted
motet auth login                         # browser sign-in for the default URL
motet auth login --api-url https://motet.example.com
```

- `auth login` opens a browser and waits for a person to sign in. **Don't sign in yourself and don't handle passwords.** Ask the person to run it, or run `motet auth login --no-browser` and give them the printed URL. Without a browser on this machine, run `motet auth login --device`: it prints a page and a code for the person to enter on any device, and waits for them.
- Sign-ins are stored per API URL, so a local stack and a hosted one stay signed in side by side.
- An expired sign-in refreshes on its own. If the refresh is refused, the error says to run `motet auth login --api-url <url>`. Pass that to the person.
- For CI and automation, set `MOTET_SERVICE_ACCOUNT_TOKEN` (or `MOTET_JWT_TOKEN`) instead of signing in. A service account's default scope, `deploy`, reaches only the deploy routes and lives 90 days; `--scope api` reaches every route its roles allow.
- With several organizations, name one with `motet --org ORG <group> ...` or `MOTET_ORGANIZATION`, or store a default with `motet org use ORG`. `motet org list --json` shows them.
- `export MOTET_JWT_TOKEN=$(motet auth token)` gives a token for `curl`.

## Common tasks

| Goal | Command |
|------|---------|
| Start or check the local stack | `motet local up`, `motet local status`, `motet local doctor`. See [references/local-stack.md](references/local-stack.md) |
| Start a bundle | `motet bundle init my-bundle` |
| Import skills from git or a zip | `motet bundle init my-skills --type skills --from GIT_URL[#PATH]` |
| Check a bundle the way publish will | `motet bundle lint . --json`, then `motet bundle check . --json` |
| Call a bundle locally, no stack | `motet bundle run my_command . --data '{"name": "Ada"}' --json` |
| Run a bundle's tests | `motet bundle test . --json` |
| Publish a bundle to a stack | `motet deploy dir-deploy . --json` |
| Install a published version for a tenant | `motet deploy install my-bundle --version <bundle_version> --json` |
| See what is deployed | `motet deploy list --json` |
| Run a command on the stack | `motet command run my-bundle.hello --data '{"name": "Ada"}' --json` |
| List or call tools | `motet tools list --json`, `motet tools call --name core.current_time --params '{}'` |
| Talk to the agent | `motet chat --message "..."` (`--new` starts a new conversation; `--agent <id>` picks the agent; `--json` prints the whole answer, and `--stream --json` every event of the turn, tool calls included, one JSON object a line) |
| Follow a task | `motet tasks watch <task_id>`, `motet tasks result <task_id> --json` |
| What ran and how it ended | `motet audit list --status failed --json`, `motet audit task <task_id> --json` |
| A bundle's own log output | `motet logs --since 15m --source bundle --json` |
| Versions on the stack | `motet version --json` (`motet --version` is this machine's CLI only) |

The full bundle loop, from `init` to calling the installed command, is in [references/bundle-loop.md](references/bundle-loop.md).

## Chat

```bash
motet chat --message "Summarize the files I uploaded today"
motet chat --message "And the ones from last week?"     # same conversation
motet chat --message "New topic" --new
```

`chat` keeps one conversation id between runs so follow-ups have context. `--agent <id>` (from `motet agents list --json`) chats with that agent instead of the default one: the conversation stays with it, so follow-ups need no `--agent`, and naming a different agent starts a new conversation. It prints the reply as plain text. `--stream` prints tokens as they arrive. Choose a model with `--provider`, `--model-name` or `--model-profile`. `--json` prints the whole answer as one JSON document (`content`, `stop_reason`, `usage`). `--stream --json` is the one output that is JSON lines, not a single document: one object a line, `{"event", "data"}` (and `"id"`), for every event of the turn, so you can see which tools the agent called; a failed turn ends the lines with the error document and exit 1. For one command's result, use `motet command run ... --json` instead of `chat`.

## Ask before you act

Confirm with the person before any command that changes shared state on a stack that isn't their own local one:

- publishing or installing a bundle (`deploy dir-deploy`, `deploy git-deploy`, `deploy install`)
- commands that take `--yes`: `deploy undeploy`, `deploy rollback`, `deploy withdraw`, and the `--yes` deletes in other groups. Pass `--yes` only after the person agrees.
- `motet local down --volumes`, which deletes the local stack's data
- anything under `tenants`, `seats`, `workers`, `grants`, `providers`, `vault` or `tool-policy`

Reading (`list`, `get`, `status`, `show`, `--help`, `docs`) needs no confirmation.
