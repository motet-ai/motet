# The bundle manifest, exec configuration and image

What a bundle declares about itself and what it runs on: its type and what a bundle of that type holds, `manifest.yaml` and its resources, `config/exec.yaml`, code shared between modules, and the image `motet bundle check` builds for a hosted bundle.

## Bundle types

A bundle has one **type**, and its names live under a **namespace** you own.

| Type | Holds |
|---|---|
| `tools` | Commands, tools and event handlers, run in the bundle's own process |
| `skills` | A set of skills (`skills/<name>/SKILL.md`), run in workspaces |
| `app` | Agents, workflows, surfaces and model profiles |

A product that needs more than one type is several bundles under one namespace: `sales` (an `app` bundle with the agent `sales.assistant`) and `sales-tools` (a `tools` bundle with the tool `sales.lookup`), each naming the other in `depends_on` when it reaches the other's parts. Those two install and uninstall together: installing `sales` where `sales-tools` is not installed is refused until both are installed (`motet deploy install sales --with-deps`). Lint refuses a bundle that mixes types (agents or skills in a `tools` bundle, say) and tells you how to split it.

The `namespace` is the prefix for everything in the bundle (`my-bundle.hello`), shared by your bundles of one product; the first publish claims it for you. The `name` is the bundle's identifier: lowercase letters, digits and hyphens.

### What the scaffold writes

`motet bundle init my-bundle` creates a `tools` bundle an organization can publish as it stands. `--type skills` scaffolds one skill folder and `--type app` one agent instead; `--namespace` picks the namespace, the bundle's name by default.

- `manifest.yaml`: `format_version`, `type: tools`, `namespace`, `name` (the slug), `version`, `description`, and an empty `permissions: {}` block with the areas listed in a comment
- `config/exec.yaml`: `runtime: python3.14`, the runtime your code runs on, and `worker_requirements_path: worker/requirements.txt`, the packages your code imports beyond the SDK. The runtime supplies only the interpreter; the SDK comes with your bundle: publish puts it and its dependencies (pydantic, PyYAML, typing-extensions) in the bundle's image beside what you list
- `worker/requirements.txt`: the bundle's own pinned packages (only a comment at first)
- `commands/hello.py`: an example `@motet.command`
- `tools/shout.py`: an example `@motet.tool` with a `schema=` model
- `tests/test_hello.py`: tests that run both with `LocalRuntime`

A bundle's code always runs in its own bundle process, on the organization's bundle seat, whoever publishes it. When your code reaches anything beyond its own parts (other tools, memory, models), name it under `permissions`; a bundle that only runs its own code keeps `permissions: {}`. See [Permissions and credentials](./sdk-permissions-and-credentials.md) for the areas and levels.

### Parts of an `app` bundle

- **Agents:** `agents/agents.yaml` with a top-level `agents:` list. Each entry defines an agent with `agent_id`, `system_prompt`, and optional `display_name`, `description`, `tool_filter`, `turn_hooks` and model settings. An agent is registered as `{namespace}.{agent_id}`. See [Configuring agents in a bundle](./agents-reference.md#configuring-agents-in-a-bundle-yaml).
- **Workflows:** one or more `.yaml` files in `workflows/`, each a single workflow with `workflow_id`, `name`, `description`, `steps`, and optional `required_inputs`, `input_parameters` and `use_for`, registered as `{namespace}.{workflow_id}`. See [Workflows reference: the file](./workflow-system.md#the-file).
- **Model profiles:** `config/models.yaml`.
- **Surfaces:** optional `config/surfaces.yaml` with a top-level `surfaces:` list. Each entry needs `id` (a channel slug, no dot) and may include `display_name` and `description`. Each organization that installs the bundle gets them in its surfaces catalog as `<namespace>.<id>`, updated with each version and removed on uninstall. In your agents' `allowed_surface_ids`, name your own surfaces by their bare id; they are qualified the same way.

A bundle does not declare MCP servers: `motet bundle lint` and publish refuse a `config/mcp.yaml` with a `services:` list, because its tools could not be called by name. An MCP server is a bundle of its own, of type `mcp` ([MCP Integration](./mcp-integration.md)); reach one your organization installed through its `mcp.<server>.<tool>` tools.

## Manifest

- **`BundleManifest`** — Pydantic model for `manifest.yaml` (`format_version`, `name`, `version`, `description`, `run_as`, `resources`).
- **`load_manifest(path: Path)`** — Load and parse `manifest.yaml` from a bundle directory; raises if missing or invalid.
- **`validate_manifest(path: Path)`** — Returns `None` if valid, or an error message naming each field (`name: Field required; version: Field required`). `motet bundle lint` and `bundle check` run it, so a manifest without `format_version`, `name` or `version`, or with a `name` that is not a lowercase slug of letters, digits and hyphens, fails locally as publish would fail it.

### Resources

A bundle that needs more than its type's default says so in `manifest.yaml`:

<!-- docs-validate: skip -->
```yaml
resources:
  min_size: large   # the smallest size class the bundle works in
  max_seats: 2      # a tools bundle only: how many seats may run its code at once (default 1)
```

- **`min_size`** — `small` (512 MiB), `medium` (1 GiB), `large` (2 GiB) or `xlarge` (3 GiB). A tools bundle runs in `medium` and up (its default is `medium`); an mcp or skills bundle in `small` to `large` (its default is `small`). An app bundle has no runtime and declares neither key. An organization installs the bundle at this class or larger. An mcp bundle's `server.yaml` or a skills bundle's `config/exec.yaml` may say `x-seat: {size_class: ...}` instead; it is read as the minimum, and lint refuses the two when they disagree.
- **`max_seats`** — A tools bundle that keeps no state outside `motet.state` may run on several seats at once, up to this number; left out, its code never runs twice.
- An organization installs the bundle at its `min_size` or a larger class and, for a tools bundle, on up to `max_seats` seats, within its plan; it changes either later without a new publish (`motet deploy seats`).
- Publish refuses a `min_size` above `large` or a `max_seats` above 4 from a publisher other than the platform. `motet_sdk.seat_resources` holds the rules (`resources_problems`, `declared_resources`), which `motet bundle lint` runs.
- A tools bundle's code may use its class's memory less 512 MiB the seat keeps for the runtime (`medium` 512 MiB, `large` 1.5 GiB, `xlarge` 2.5 GiB; `seat_resources.bundle_process_memory_mib`). `motet bundle run` gives the bundle process the memory of the class the platform runs it in with no install setting (its type's default, `medium`, raised to its `min_size` or `x-seat.size_class`), prints its peak and warns when it ran out or came within 10% of the limit.

## Exec configuration

`config/exec.yaml` says what image a bundle's scripts and, for a hosted bundle, its commands run on. Every key is optional; the linter refuses any other key.

| Key | Meaning |
|---|---|
| `base_image_stack` | The image stack the bundle's exec image builds on and its workspaces run: `python-minimal` (the default when nothing else decides), `code` (Python with `uv`, Node, git, build tools, LibreOffice, Poppler, pandoc), `python-office`, `python-browser`, or a stack the operator registered |
| `runtime_capabilities` | Instead of naming a stack, what the scripts need; the platform picks a pinned stack that declares them all, and lint fails when none does |
| `requirements_path` | A bundle-relative file of plain package requirements (name, extras, version specifiers, markers; no options, URLs or paths). Publish builds the exec image on the stack with these packages, pinned by digest |
| `runtime` | A hosted bundle's: the runtime its bundle process runs on. `python3.14` (the default when the key is left out), or `node26` (a bundle written in TypeScript, on that Node major; see [TypeScript bundles](./typescript-bundles.md)). Lint refuses any other value, and the package listing shows each version's runtime with the SDK version and interface version its bundle process speaks |
| `worker_lockfile_path` | A `node26` bundle's: its npm lockfile (`package-lock.json`, lockfile version 3), beside its `package.json`. Its image installs exactly these packages, and never runs an install script |
| `worker_requirements_path` | The same for the bundle's **worker** image: the packages its commands and tools import beyond the SDK and its dependencies, which every Python bundle's image gets. Do not list `pydantic` or `motet-sdk` for their own sake; a `motet-sdk` line is read as a range the publishing release's SDK must satisfy (publish refuses one it does not, naming both versions), and a pin that conflicts with what the SDK needs fails publish with the resolver's message. A bundle with commands or tools is hosted with or without it: its code runs in its own process on its own seat ([Where your code runs](./sdk-reference.md#where-your-code-runs)) |
| `oci_image_ref` | A pre-built exec image, `name@sha256:…`; when set it wins over any build |
| `exec_artifact_digest` | A digest recorded beside `oci_image_ref` |
| `x-seat` | A skills bundle's: `{size_class: medium}` runs its skill workspaces in a larger class: `small` (the default: 512 MiB, 1 vCPU, 2 GiB `/scratch`), `medium` (1 GiB, 2 vCPUs, 5 GiB) or `large` (2 GiB, 2 vCPUs, 10 GiB). The installing organization's admin approves it with the rest, and a later version that asks for a larger class waits for its admin as one that reaches more network does |
| `network` | A skills bundle's: what its skill scripts may reach. `none`, `open` (the public internet), or `{hosts: [api.deepl.com, "*.deepl.com"]}` (a name, `*.` for its subdomains, or an IP address; at most 64). Left out, it is `none` when another organization installs the bundle and `open` for the organization that published it. A tools bundle's: the hosts its commands and tools may reach, `{hosts: [...]}` or `none`. Its seat refuses a request to any other host (`403`, naming the list), and `LocalRuntime` and `bundle run` do the same. Left out, or `open`, its code reaches any public host |
| `credentials` | A skills bundle's credentialed upstreams (at most 16): `[{name, host, header, scheme}]`, e.g. `{name: deepl, host: api.deepl.com, header: Authorization, scheme: DeepL-Auth-Key}`. `name` is a secret `manifest.yaml` declares under `secrets:` (lowercase letters, digits, `_`); `host` is one host name that `network`'s hosts list; `header` is where the value goes, after `scheme` when one is given. A script reaches it at `$MOTET_UPSTREAM_<NAME>` and the workspace's proxy adds the header for that host; the script never holds the value. A credential may instead name each person's Lockbox entry: `{name, entry, from: person, access, scopes_needed, description}`, e.g. `{name: github, entry: github, from: person, access: read}`. `entry` is a service's Lockbox id (`github`, `google_workspace`), `access` is `read` or `write` (the default), `scopes_needed` lists the scopes the person's sign-in must hold before the skill can use it (a service that takes a token has none, and lint refuses it there), and `description` is one line. It declares no secret, host or header: the service's hosts are added to `network`, which must be a host list and may be empty. The workspace's proxy adds each person's credential to requests for those hosts once they allow the bundle; a script never holds it and has no `$MOTET_UPSTREAM_<NAME>` for it. A bundle secret that cannot be a header may be delivered into each command instead: `{name, delivery: env, env, description}` sets the variable `env` to the value, `{name, delivery: file, path_env, description}` writes it to a file in memory and sets `path_env` to its path, e.g. `{name: db_password, delivery: env, env: PGPASSWORD}`. `name` is a declared secret, the variable is upper case and not one the workspace sets itself, and no host list is needed. The scripts receive the secret, so lint warns and the install screen flags it; a managed process gets none, and an exact copy in a command's output reaches the agent as `***`. `delivery` on a credential that names an entry is refused |

The installing organization's admin approves `network` and `credentials` on the install screen, with the rest of what the bundle reaches; a later version that reaches more (a tools bundle's too, once the installed version lists its hosts), or adds or changes a credential, is not installed for an organization that follows the newest until its admin installs it there, and a skill's activation tells the person what it may reach and which secrets it sends where. `motet_sdk.exec_config` reads the fields (`declared_network`, `install_network`, `NetworkPolicy.widens`, `declared_credentials`, which answers an `UpstreamCredential` for a bundle secret and, given the proxy parts of the services it may name (`parts=`), an `EntryCredential` for a person's entry, `credentialed_network`, `credential_problems`, `adds_credentials`, `declared_size_class`, `raises_size_class`) as lint and the platform do, and `motet_sdk.bundle_runtimes` reads `runtime` (`declared_runtime`, `BUNDLE_RUNTIMES`, `DEFAULT_RUNTIME`). `motet_sdk.inline_script` reads a skill script's PEP 723 `# /// script` block (`inline_scripts`, `read_block`, `InlineScript.problems`, `inline_dependencies_sha256`) as lint and the catalog do.

Nothing is installed when a skill runs: its packages are the exec image's. A script with inline dependencies (a PEP 723 `# /// script` block) runs with `uv run`, which installs the packages publish built into the image (`code`, the default for such a bundle, or a pinned `python-office`). A new version whose requirements and blocks are unchanged keeps the image the last one was built with, so a block with no lockfile keeps the packages it first resolved until you change the block or add a lockfile (`uv lock --script`); the platform audits the image's packages again every day and tells you of a fixable HIGH or CRITICAL finding. A skill describes its commands only in its `SKILL.md`.

## Code shared between modules

Files whose names start with `_` are **not** loaded as command or tool modules, so use them for shared code. Each directory (`commands/`, `tools/`) is a real Python package, so import them with a plain relative import:

```python
# commands/_client.py — shared helper, not loaded as a command
import httpx


def fetch(url: str) -> dict:
    return httpx.get(url, timeout=10).json()
```

```python
# commands/report.py
from . import _client


@motet.command()
def report(data: ReportData, motet: MotetContext) -> dict:
    """Fetch the report at the given URL."""
    return {"payload": _client.fetch(data.url)}
```

Notes:

- Prefer sharing **within** a directory. Reaching across (`from ..commands import _client` inside a `tools/` module) does work, but only because `commands/` loads before `tools/` by default — it breaks if you reorder `load_order` in `manifest.yaml`. Keep a helper next to each caller, or publish shared code as a real dependency.
- Redeploys pick up edited helpers, so you can change a helper's signature and its callers together in one deploy.
- Helpers are ordinary modules — the linter does not require tool/command metadata on them.

## Building and checking an image

A hosted bundle's image is built from a recipe that ships with the SDK (`motet_sdk.bundle_build`): `bundle.Dockerfile` on the runtime's base (for `python3.14` the platform's CPython 3.14 and nothing else: no pip, no packages), over a context of your `worker_requirements_path` file, this SDK packed as a wheel (`motet_sdk.bundle_build.sdk_wheel`; it is never fetched from a package index), the locked build tools and the build step. The image's `/opt/bundle` holds the SDK, its dependencies and your packages, and the SDK stays the one the image was built with. The platform builds it this way at publish, and **`motet bundle check`** builds it the same way on your machine or in CI:

```bash
motet bundle check .                 # lint, permissions, and for a tools bundle the image, describe inside it, the content key
motet bundle check . --json          # the same report as JSON, for CI
motet bundle check . --platform linux/amd64   # build for the platform's hosts (the content key includes the architecture)
```

It needs Docker and nothing of the platform. A `skills` or `app` bundle has no code, so the check skips the image and describe steps and says so. The runtime's base is found beside the `bundle-base` ref, by default `ghcr.io/motet-ai/bundle-base:v<SDK version>` (so `ghcr.io/motet-ai/bundle-base:py3.14-v<SDK version>` for `python3.14`; `--base` or `MOTET_BUNDLE_BASE_IMAGE` to change the ref). The linter is the platform's, run as its own process: this interpreter when the Motet runtime is installed, otherwise inside the release's `worker-base` image. Beside it, the SDK's contract checks (`motet_sdk.bundle_build.contract`) run here in every case: the manifest against `BundleManifest`, its type and namespace (`motet_sdk.bundle_types`), every name the bundle imports from `motet_sdk` (a missing one is named with the nearest matches; `tool`, `command` and `on` point at `@motet.…`), and `@motet.tool` called with a non-empty `description`. `motet bundle lint` runs the same two. The report lists your commands and tools with their input fields, the packages your requirements installed and any audit findings, and says what it did not check. The **content key** (`motet_sdk.bundle_build.content_key`) is a hash of your requirement set (the file's requirement lines; comments and order do not count), the SDK wheel, the base's identity (its interpreter and machine, read inside the base) and the build tooling; publishing the same key gives the same image, and two of your bundles with the same requirement set share one. A Node bundle's key also names the bundle.
