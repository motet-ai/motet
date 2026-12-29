# Motet Developer Kit (SDK)

SDK for building Motet bundles (commands, tools, workflows) that run on a Motet runtime. Use this package when you do not have access to the full Motet source tree.

## Install

```bash
pip install motet-sdk          # what bundle code needs (pydantic, PyYAML)
pip install "motet-sdk[cli]"   # with the motet command (no Motet runtime needed)
pip install "motet-sdk[link]"  # the device link contract (cryptography); motet-device depends on it
pip install "motet-sdk[shell]" # the shell command rules (tree-sitter-bash); motet-device depends on it
```

## CLI

The **entire** `motet` CLI lives in this package (`motet_sdk.cli`) and never imports the Motet runtime: the bundle loop needs only this package and Docker, and every other group talks to a stack over its API. Every command exits non-zero on failure, and with `--json` prints its answer, or `{"ok": false, "error": {"kind", "message", ...}}`, on stdout. The CLI covers bundle, local, command, deploy, chat, artifacts, models, tools, memories, traces, schedules, vault, workers, workflows, conversations, events, identity, cost, auth, setup, debug, agents, providers, seats, skills and more:

```bash
motet --version                # SDK / product version (same number as the runtime)
motet version                  # Running-stack versions (API + workers + siblings; requires auth)
motet bundle init my-bundle     # Scaffold a hosted bundle: manifest with permissions, config/exec.yaml, a command, a tool, tests
motet bundle lint my-bundle    # The platform's linter and the SDK's contract (manifest, motet_sdk names, tool descriptions)
motet bundle check my-bundle   # Lint, permissions, hosted, image built as publish builds it, describe, content key (Docker)
motet bundle run my_cmd my-bundle --data '{}'  # One call in the bundle's image against a local runtime stand-in
motet bundle test my-bundle    # The bundle's own tests (pytest) inside its image
motet bundle hot-deploy .      # POST to /api/v1/deploy/hot (requires running stack)
motet local up                 # Pull published images (use --build to rebuild from this tree)
motet local down               # Stop local stack; also removes its own seats (MCP server seats included), not another stack's
motet local status             # Container status + workers readiness
motet command list             # List deployed commands (requires running stack)
motet chat --message "Hello"   # Chat with AI (requires running stack)
motet artifacts indexing-status <artifact_id>
# ... and all other motet commands
```

When using the full Motet repo, the repo's `motet` entry point delegates to this package; install both (`pip install -e .` and `pip install -e motet-sdk`) so the full stack and CLI are available.

### Agent skill

The package ships an agent skill that teaches a coding agent to drive Motet through `motet`: signing in, the local stack, the bundle loop, publishing, chat, and the `--json` output contract. It is in the Agent Skills format (`SKILL.md` and `references/`) at `motet_sdk/agent_skill/motet/`. `motet setup skill` installs it for your user, and `--project DIR` installs it for one project:

```bash
motet setup skill                 # ~/.claude/skills/motet/
motet setup skill --project .     # ./.claude/skills/motet/
```

It will not replace a folder that is already there unless you pass `--force`.

## Usage

```python
from motet_sdk import motet, MotetContext
from pydantic import BaseModel, Field
from typing import Any, Dict

class MyCommandData(BaseModel):
    input_value: str = Field(..., description="Input")

@motet.command(timeout_seconds=60)
def my_command(data: MyCommandData, motet: MotetContext) -> Dict[str, Any]:
    result = motet.tools.execute("some_tool", {"arg": data.input_value})
    return {"result": result}
```

## Where a hosted bundle's code runs

A hosted bundle's commands and tools run in their own process inside the bundle's seat (`motet_sdk.process.host serve`, the host of the SDK in the bundle's own packages), on the platform's interpreter for the bundle's runtime, behind `RemoteMotetContext` (`motet_sdk.process.remote_context`): every `motet.*` call is an upcall the seat's runtime serves with the command's real context, over JSON-RPC 2.0 on a Unix socket. Your code does not change; the same `motet_sdk` imports and the same `MotetContext` contract hold in both places. Every call of the bundle's commands, tools and handlers goes to this seat, so a bundle is its own routing component (`bundle:<id>`) and `@motet.command` takes no routing arguments (lint and publish refuse routing keywords such as `preferred_pool_type`); work another worker does goes through a core tool, such as `core.device_shell` on the person's device. `motet_sdk/process/interface_v1.json` is the description of every call and upcall (with its JSON Schema and named errors), `python -m motet_sdk.process.host describe` prints a bundle's command and tool descriptors (publish runs it inside the built image), and `motet_sdk.process.init` is the PID-1 init of a bundle container on Docker.

## Testing

Use `MockMotetContext` in unit tests, injecting the resources your command
touches (`memory`, `tools`, `models`, `agents`, `workflows`, `schedules`,
`commands`, `conversations`, `vault`, `lockbox`, `events`, `artifact_store`).
`motet.lockbox` defaults to an empty `MemoryLockbox`; pass
`MemoryLockbox({"github": "ghp_test"})` to give your code a person's entry,
or a state name to exercise `LockboxEntryUnavailable` (a mapping with
`state` adds its `reason` and `missing_scopes`, for `needs_scopes`).
`motet.state` works without setup: it is an in-memory store on the mock, with
the seat's key and value rules (`motet_sdk.state_rules`: a value at most 256 KB
of JSON). The
mock keeps what a command streams and publishes (`stream_events`,
`stream_tokens`, `published_events`; a published event carries the mock's
`tenant_id`, an `event_id` and the runtime's `provenance`, one naming another
tenant raises `PermissionError`, and with `bundle_id=` set its kind is put in
the bundle's namespace as a seat does, as in the runtime), and `MemoryFacts`,
`MemoryConversations`, `MemoryArtifactStore` and `RecordingEventBus` from
`motet_sdk.testing` stand in for `memory`, `conversations`, `artifact_store`
and `events`. `MemoryFacts` and `MemoryConversations` answer with the models
the runtime returns (`Fact`, `StoreResult`, `ForgetResult`,
`ConversationSearchResult` from `motet_sdk.models`).

```python
from unittest.mock import Mock

from motet_sdk import MockMotetContext

def test_my_command():
    motet = MockMotetContext(tools=Mock(execute=Mock(return_value={"ok": True})))
    result = my_command(data=MyCommandData(input_value="x"), motet=motet)
    assert "result" in result
```

Resources are exposed as read-only properties, so pass them to the constructor
rather than assigning afterwards. Methods like `do`, `join`, `apply`, and
`maybe` raise `NotImplementedError` by default — override them on the instance
to stub sub-command calls.

For `resumable=True` commands, use `run_resume_check` to verify the body
survives suspend/resume: it forces every `suspend=True` composition call
through an in-memory suspend/resume cycle and fails on unstable call order
or a child executed twice:

```python
from motet_sdk import run_resume_check

def test_my_command_is_resume_safe():
    report = run_resume_check(
        my_command,
        MyCommandData(input_value="x"),
        child_results={"fetch_page": {"content": "..."}},
    )
    assert report.resume_count >= 1
```

Bundle lifecycle hooks (`@motet.on_hibernate`, `@motet.on_wake`) are
recorded by the SDK; `run_hibernate_wake_cycle` calls them in the order a
worker does around a snapshot:

```python
from motet_sdk import motet, run_hibernate_wake_cycle

@motet.on_hibernate
def close_pool() -> None:
    pool.close()

@motet.on_wake
def open_pool() -> None:
    pool.open()

def test_the_pool_survives_a_snapshot():
    assert run_hibernate_wake_cycle(clear=True)["on_wake"] == ["open_pool"]
```

`motet_sdk.tool_description.description_problems(text)` is the check `motet bundle lint` runs on a `@motet.tool` description: it lists what the text does not say (when to use the tool, when not to, what it returns), so a test can assert it is empty.

## Bundle manifest

Validate a bundle directory:

```python
from pathlib import Path
from motet_sdk import load_manifest, validate_manifest

manifest = load_manifest(Path("my-bundle"))
err = validate_manifest(Path("my-bundle"))  # None if valid
```

## How to test (Phase 1)

With the full Motet repo:

1. **Run all bundle loading tests** (a worker loads a bundle's agents, skills and workflows, and registers its commands and tools as proxies; it never imports bundle code):
   ```bash
   pytest tests/unit/test_bundle_loading.py -v
   ```

2. **The bundle process:** a bundle's code runs in its own process, which `LocalRuntime` and `motet bundle run` start the way a seat does:
   ```bash
   pytest tests/unit/bundles/process -v
   ```

3. **SDK-only (no runtime):** Install the SDK and run bundle code in tests using `MockMotetContext`; the decorator is a no-op so you can call the function directly.

## Example: Run `get-news.news_aggregation`

With the full Motet repo checked out, you can run the new browser-assisted
workflow example end-to-end.

1. **Initialize local fixture repos:**
   ```bash
   bash tests/bundles/setup_repos.sh
   ```

2. **Deploy the example bundle:**
   ```bash
   curl -s -X POST $MOTET_API_URL/api/v1/deploy \
     -H 'Content-Type: application/json' \
     -d "{\"repo_url\":\"file://$(pwd)/tests/bundles/.repos/get-news\",\"ref\":\"main\",\"path\":\".\"}"
   ```

3. **Execute the workflow via `core.workflow_execution`:**
   ```bash
   curl -s -X POST $MOTET_API_URL/api/v1/commands \
     -H 'Content-Type: application/json' \
     -d '{
       "command_type": "core.workflow_execution",
       "data": {
         "workflow_id": "get-news.news_aggregation",
         "context": {
           "topic": "AI regulation",
           "max_sources": 4,
           "fetch_tool_name": "core.http_get_browser",
           "max_chars": 2500,
           "min_overlap_terms": 2,
           "include_source_links": true,
           "max_items": 4
         }
       }
     }'
   ```

The workflow returns structured step outputs and a final digest payload from
`get-news.build_digest`.

For broad prompts like "get news", you can call the no-arg workflow alias:

```json
{
  "command_type": "core.workflow_execution",
  "data": {
    "workflow_id": "get-news.top_headlines"
  }
}
```

## Device link

`motet_sdk.link` (the `link` extra) is the contract between a person's device and their organization's device broker seat: the device runtime (`motet-device`) is one end and the broker seat the other. Bundle code does not use it; a bundle reaches a device through the device tools (`core.device_file_read`, `core.device_shell`, ...).

- `link/device.py` and `link/device_v1.json`: the `device_v1` interface (methods, directions, params and result schemas, named errors, each tool's leaf arguments and result); `DEVICE_LEAVES` is the list of device tools (`device_shell`, `device_file_read`, ...), named `core.<leaf>` on the platform; `INTERFACE_VERSION` is the contract version both ends must speak (the broker refuses another with "update motet-device").
- `link/noise.py`: `Noise_IK_25519_ChaChaPoly_BLAKE2s`, key pairs and base64 public keys (checked to be 32 bytes).
- `link/session.py` and `link/peer.py`: JSON-RPC frames inside the Noise session, held to `device_v1` at both ends.
- `link/relay.py`: the device relay's outer protocol (frames, hellos, one channel per device), its two clients, `FrameWriter` and `parse_host_port`. The relay splices bytes and cannot read them.
- `link/device_home.py`: the device's home, `~/.motet/devices/<profile>/`, which `motet device` writes and the device runtime reads (key, registration, relay CA, `config.json` with the folders, switches, `exec_unsandboxed`, the `exec_env` names a command may see, the `exec_read` paths it may read, the `exec_network_hosts` it may reach, the `exec_deny` patterns it refuses and `exec_escalation`, everything off until turned on); `exec_warnings` is what `motet device status` and the device's `describe` warn of. It also holds `link.json`, where the running runtime says whether its link is up, which `motet device status` shows.

`shell_rules.py` (the `shell` extra) is the one matcher for the rules on `core.device_shell`: it splits a command line with tree-sitter-bash into every simple command, names what forces a prompt (substitution, `eval`, `sh -c`, a line it cannot read), and holds each subcommand to command patterns (`git push *`), deny before approve before ask before allow. The platform holds a command to an organization's and a person's rules with it, and the device to its own `exec_deny`.

`motet_sdk.link` imports nothing itself, so the SDK loads without `cryptography`. Full reference: `docs/developer_onboarding/device-link.md`.

## Source layout

Module map of the installed package: **`src/motet_sdk/README.md`**. CLI internals: **`src/motet_sdk/cli/README.md`**. Example bundles: **`examples/README.md`**.
- `src/motet_sdk/process/`: the bundle process (`wire`, `interface`, `errors`, `remote_context`, `host`, `init`) and `interface_v1.json`; `runner`, the one command runner the workspace seat and the device share (`run_call`: a command in its own process group, its output capped, never held open by a background child that keeps the output; `on_output` sees each chunk as it is read, and `OutputBatcher` passes it on batched, decoded and capped)
- `src/motet_sdk/link/`: the device link (`device`, `noise`, `session`, `peer`, `relay`, `device_home`) and `device_v1.json`
- `src/motet_sdk/shell_rules.py`: the shell command rules
- `typescript/`: the TypeScript SDK (npm `@motet/sdk`): the bundle-process host, the `motet` context, `command` / `tool` / `handler` registration, the wire, the named errors and the interface's types generated from `interface_v1.json` (`typescript/README.md`)

## License

Apache-2.0

A worked CI pipeline (check, test, publish, staging, a gate, production) is in `examples/ci/bundle-pipeline.yml`.
