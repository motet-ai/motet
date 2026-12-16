# Bundle Test Fixtures — Bundle Deployment

This directory holds source files for test bundles used to verify the full
Motet Bundle Deployment pipeline (fetch → validate → publish → reload →
execute).

## Directory Layout

- `setup_repos.sh`: initialise local git repos from sources
- `calculator/`: richer test bundle (command, tool, workflow)
- `agent-configured/`: config-only bundle (agent registry entries)
- `prompt-probe/`: config-only bundle with the long-conversation evaluation's agent (`prompt-probe.keeper`), whose instructions hold numbered check words no model can guess
- `bad-lint/`: intentionally broken (negative lint tests)
- `hosted-demo/`, `hosted-caller/`: hosted bundles (their own image, a bundle seat)
- `lockbox-demo/`: a tools bundle whose own code uses the calling person's GitHub Lockbox entry (`permissions.entries`, the hosts in `config/exec.yaml`): `github_whoami`, `github_reach` (a host the bundle did not declare is refused) and `github_echo` (the value in a result, which the seat keeps out)
- `lockbox-google-skill/`: a skills bundle whose script (`drive-peek`) lists a few of the person's Drive file names through the workspace's proxy, with a credential naming `google_workspace` that needs the Drive scope (`scopes_needed`)
- `lockbox-google-tools/`: a tools bundle whose `drive_count` tool uses the calling person's Google sign-in through `motet.lockbox.use`, its manifest naming `{entry: google_workspace, scopes_needed: [drive]}`, so a sign-in without the Drive scope gets the Reconnect card
- `hosted-demo-ts/`: `hosted-demo` written in TypeScript on `@motet/sdk` (`motet-sdk/typescript`), with its own `node --test` tests on the SDK's mock context; it runs under `motet bundle run` with the TypeScript host (`MOTET_LOCAL_BUNDLE_HOST`). The platform does not run Node bundles, so it is not published
- `local-probe/`: a hosted bundle that exercises the local runtime stand-in
- `activity-demo/`: a hosted bundle with a labelled command (activity rows), the stream rules and a tool with live output
- `evt-watch/`, `evt-follow/`: hosted bundles with event handlers, one following the other's declared event
- `media-probe/`: a hosted bundle whose command and tool call a media command (`core.derive_video_visuals`)
- `projfacts-demo/`: a hosted bundle that writes a project fact (`memory: project_write`)
- `weather-mcp/`: an `mcp` bundle (the `weather` server, from `motet-weather-mcp:local`) the platform publishes

## Bundle Summaries

### `calculator`
- **Command**: `calculator.calculate` — performs add / subtract / multiply / divide.
- **Tool**: `calculator.math_tool` — wraps `calculate` for LLM use.
- **Workflow**: `calculator.multi_step_calc` — two-step workflow: add A+B, then multiply by C.
- **Purpose**: Validates command + tool + *workflow* loading, namespacing, and execution.

### `bad-lint`
- **Command**: `bad-lint.broken_command` — contains a deliberate syntax error.
- **Purpose**: Negative test — `POST /api/v1/deploy/validate` must stream `lint_error` events
 for this bundle and must **not** register anything.

### `agent-configured`
- **Agent config**: `agents/agents.yaml` defines `agent-configured.support` (alias: `helpdesk`).
- **Purpose**: Validates bundle-driven agent registry integration during reload/unload.

### `local-probe`
- **Commands**: `local-probe.probe` (one upcall of each kind: state, memory, its own tool, a composed command, a model, the vault, an event, and a tool its manifest does not name), `local-probe.double`, `local-probe.fetch` (outbound HTTP through the process's proxy), `local-probe.vault_probe` (each vault read and write: its own space per tenant and per user, shared credentials read-only; the value or the exception). Its manifest declares two secrets, `api_token` (required) and `region`.
- **Tool**: `local-probe.shout`.
- **Purpose**: `motet bundle run` and `motet_sdk.testing.LocalRuntime` tests: the answers, the refusal a seat gives, state that persists, egress to public addresses only.

### `activity-demo`
- **Commands**: `activity-demo.lookup_orders` (declared `activity="Looking up orders"`: the runtime writes its `activity` row, `source` `activity-demo`, when it starts and ends) and `activity-demo.count_orders` (no label, no row). Both write their own `orders_counted` event and try to write Motet's `end` frame, which the bundle's context refuses with `PermissionError`; the result reports the refusal.
- **Tool**: `activity-demo.import_orders` writes a progress line per batch and a warning on stderr with `motet.tool_output`; they show on the tool call's card while it runs.
- **Purpose**: Checking activity labels, the bundle stream rules and a tool's live output on a real bundle seat and with `motet bundle run`.

### `evt-watch`
- **Handlers**: `on_hello_tool` (`core.tool_execution_completed` where the tool is `hello-world.*`, as `evt-watch/bot`, tenant scope; publishes the declared `evt-watch.tool_seen`), `on_boom` (always raises: retries, then the dead letter), `on_ping` (publishes another ping: the depth cap ends the loop), `on_order_webhook` (`webhook.e2e-orders.order_created` where `payload.total` is 10 or 20).
- **Commands**: `evt-watch.fire` (one boom, one ping), `evt-watch.report` (what the handlers recorded).
- **Purpose**: `tests/unit/bundles/test_event_handler_fixtures.py` with `LocalRuntime`, and a dev stack for delivery, retries, the dead letter, the depth cap and webhooks.

### `evt-follow`
- **Handler**: `on_tool_seen` on `evt-watch.tool_seen`, through `depends_on: [evt-watch]`.
- **Command**: `evt-follow.report`.
- **Purpose**: A cross-bundle handler of a declared event, tested in the same places.

### `media-probe`
- **Command**: `media-probe.derive_probe` stores the video it is given (`video_b64`) as the bundle's own artifact, runs `core.derive_video_visuals` on it by name and returns the derivation's keys, the `worker_id` that ran it and its `component`.
- **Tool**: `media-probe.derive_probe_tool`, the same through `core.tool_call` (or on a video artifact already stored, `source_artifact_id`).
- **Purpose**: A dev stack check that a bundle seat's call to a media command reaches the tenant's media seat (`component` `core.media`). `tests/unit/bundles/test_probe_bundles.py` holds its lint and catalog.

### `projfacts-demo`
- **Command**: `projfacts-demo.write_fact` writes one project fact through `motet.memory.store(scope="project")` and returns the store's answer: the fact is held until a tenant admin approves it, and only then does a turn in the project see it.
- **Purpose**: A dev stack check of bundle-written project facts (`memory: project_write`, the held and approved flow). `tests/unit/bundles/test_probe_bundles.py` holds its lint and catalog.

## SDK Examples

`hello-world` and `celebs` live in `motet-sdk/examples/bundles/` as SDK-facing
examples and remain consumable by `tests/bundles/setup_repos.sh`.

## Running Locally

### 1. Initialise local git repos (one-time, or after changing sources)

```bash
cd /path/to/imf
bash tests/bundles/setup_repos.sh
```

This creates `tests/bundles/.repos/<name>/` for each bundle source. The
`.repos/` directory is gitignored.

### 2. Validate a bundle (SSE stream)

```bash
curl -s -N -X POST http://localhost:8000/api/v1/deploy/validate \
 -H 'Content-Type: application/json' \
 -d '{"repo_url":"file:///$(pwd)/tests/bundles/.repos/hello-world","ref":"main","path":"."}'
```

### 3. Deploy a bundle

```bash
curl -s -X POST http://localhost:8000/api/v1/deploy \
 -H 'Content-Type: application/json' \
 -d '{"repo_url":"file:///$(pwd)/tests/bundles/.repos/hello-world","ref":"main","path":"."}'
```

### 4. Run the deployed command

```bash
# Via the Motet UI — start a conversation and ask the assistant:
# "Run the hello-world.hello_world command with name Alice"
#
# Or via the commands API:
curl -s -X POST http://localhost:8000/api/v1/commands \
 -H 'Content-Type: application/json' \
 -d '{"command_type":"hello-world.hello_world","data":{"name":"Alice","shout":false}}'
```

## Integration Tests

See `tests/integration/api/test_deploy_api.py` for the automated tests that
deploy these fixtures (from `tests/bundles/.repos`) on the Docker test stack.
