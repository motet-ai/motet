# Local Development Setup

For a developer who runs the whole Motet stack on their own machine, to evaluate it or to work on it. This guide covers setting up the environment, configuring and running the stack, reloading after a change, and the tools for seeing what it does. The local stack is for development and evaluation. Running Motet for your own company is allowed under the FSL; offering it to others as a service is not. A production deployment of your own is not documented (`hello@motet.dev`).

## Set up the environment

### Prerequisites

Before you begin, ensure you have:

- **Python 3.14** installed (the repo's `.python-version`; `uv sync` uses an installed 3.14 or downloads one)
- **A C compiler** (`uv sync` builds one small package from source): the Xcode Command Line Tools on macOS
  (`xcode-select --install`), `build-essential` on Debian and Ubuntu
- **[uv](https://docs.astral.sh/uv/)** installed
- **Docker** and **Docker Compose** installed
- **Git** installed
- **Code Editor** (VS Code, PyCharm, etc.)

### Initial setup

```bash
# Clone the repository
git clone https://github.com/motet-ai/motet.git
cd motet

# Create .venv with the runtime and the SDK in editable mode, plus the
# dev group (pytest, black, isort, flake8, mypy), at the versions in uv.lock
uv sync
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
```

**Why editable install?** The environment uses your source tree instead of copies in `site-packages`, so code changes (including CLI/compose behavior) take effect without reinstalling.

### motet on your PATH

After `uv sync` (or `pip install -e motet-sdk` and `pip install -e .`), the `motet` command is available **in the environment you installed into**:

- **With the project virtualenv (recommended for development)**  
  Activate it (`source .venv/bin/activate`); `uv sync` puts `motet` in `.venv/bin/`, which is on your PATH while the venv is active. No extra steps.

- **User install (available in every terminal without activating a venv)**  
  From the project root:
  ```bash
  pip install -e motet-sdk --user
  pip install -e . --user
  ```
  Scripts go to `~/.local/bin`. Ensure that directory is on your PATH (e.g. in `~/.zshrc` or `~/.bashrc`):
  ```bash
  export PATH="$HOME/.local/bin:$PATH"
  ```
  Then run `motet` from any terminal.

- **System Python**  
  Installing with system/sudo pip can put `motet` in `/usr/local/bin` (usually on PATH), but is not recommended for day-to-day development to avoid mixing with system packages.

### Dependencies and the lock

`pyproject.toml` declares the runtime's dependencies and one dependency group per image (`base` for the slim `worker-base`, `worker`, `core` for the platform worker, `api`, `seat-runtime`, `scheduler`, `migrator`, `vault-init`, `embedding`, `whisper`, `test`). `uv.lock` pins all of them for macOS and Linux. Each image installs `docker/locked/<group>.txt`, a hash-pinned export of its group, so an image gets exactly the locked versions.

To add or change a dependency, edit `pyproject.toml`, run `uv lock`, and regenerate each affected `docker/locked/<group>.txt` from the lock with `uv export --frozen --only-group <group> --no-emit-project --no-emit-local --no-header --no-annotate`. A group that pulls Linux torch also carries the PyTorch CPU index as an `--extra-index-url` line, as the shipped files show. Keep `pyproject.toml`, `uv.lock` and `docker/locked/` in step: versions change only through the lock. `motet local up` on a pre-release checkout rebuilds the images when a locked file changes.

## Configure the stack

### Environment variables

Motet uses environment variables for configuration. Create a `.env` file in the **repo root before** `motet local up` — Docker Compose reads that file.

You need **at least one** model provider key. The stack default is Anthropic Claude Haiku 5.5, so set `MOTET_ANTHROPIC_API_KEY`. Add other keys only for providers you will select. Provider ids and flagship model names are on [Supported models](./supported-models.md).

```bash
# Redis Configuration
MOTET_REDIS_URL=redis://localhost:6379/0
MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL=redis://localhost:6379/1

# Feature Flags
MOTET_ENABLE_VECTOR_MEMORY=true

# Model Configuration (stack default: Anthropic Claude Haiku 5.5)
MOTET_MODEL_PROVIDER=anthropic
MOTET_MODEL_NAME=claude-haiku-5-5
MOTET_ANTHROPIC_API_KEY=your-anthropic-key-here
# Optional: Moonshot / Kimi K3 when selected in the UI
# MOTET_MOONSHOT_API_KEY=your-moonshot-key-here
# Optional: DeepSeek V4.1 Flash (deepseek-v4.1-flash / deepseek-flash; also deepseek-v4-flash / deepseek-v4-pro)
# MOTET_DEEPSEEK_API_KEY=your-deepseek-key-here
# Optional: Meta Muse Spark (muse-spark-1.3)
# MOTET_META_API_KEY=your-meta-model-api-key-here
# Optional: Gemini
# MOTET_GEMINI_API_KEY=your-gemini-key-here

# The operator's MCP servers local up publishes
MOTET_OPERATOR_MCP_SERVERS=config/operator_mcp_servers.yaml

# Observability
MOTET_TRACE_ENABLED=true

# Development
MOTET_DEBUG_MODE=true
MOTET_LOG_LEVEL=DEBUG
```

### YAML configuration

An MCP server is an `mcp` bundle, and an organization runs the versions it installed, each in an MCP server seat of its own. `config/operator_mcp_servers.yaml` holds the operator's servers: at the end of `motet local up` the platform container publishes each of its `services:` entries as an `mcp` bundle. The test servers `weather`, `everything_http_test` and `changing_tools_test` (a server whose own tools add, remove and change its tool list while it runs) are installed for `acme`; `playwright`, `google_workspace` and `github` are installed for `operator` and are in every other organization's gallery to install (Manage › MCP servers › Gallery, or `motet mcp gallery add playwright`). A server whose image is not on your Docker engine is reported and skipped; build it with the `docker build` line in its entry's comment and run `local up` again:

```yaml
services:
  - service_id: "weather"                # the mcp bundle's name: tools are mcp.weather.<tool>
    transport: "stdio"
    exec_image: "motet-weather-mcp:local"
    x-build:                             # how the deploy builds the image; not part of the published server
      dockerfile: "docker/images/weather-mcp/Dockerfile"
      context: "."
    command: "mcp-weather"
    env:
      ACCUWEATHER_API_KEY: "${ACCUWEATHER_API_KEY}"

    # Instance sharing and lifecycle
    state_model: "stateless"
    credential_scope: "project"
    visibility: "project"
    lifecycle_duration: "permanent"
```

See [Package an MCP server as a bundle](./mcp-integration.md) for publishing a server of your own as an `mcp` bundle.

## Running the local stack

`motet local` is the supported way to run Motet on your machine. Starting Redis, Postgres, workers, and the API as host processes is unsupported — the stack is more than those four services, and that path is not kept current.

Compose runs the platform's services, the platform's Valkey among them
(`redis`, behind `redis-tls`). Each tenant's keys are in a Valkey of its own,
a `valkey_*` seat the platform starts when it provisions the tenant, which
every service reaches through `valkey-gateway`. A tenant's workers and MCP servers run in **seats**: containers the platform makes when they are first needed (a worker on the tenant's first request, or at `local up` for `acme`; an MCP server on its first call). A worker seat is a clone of a seat template (`worker-1`, `media-1`), and an MCP server seat runs the server's own image with the runtime of the `seat-runtime` template; `local up` creates the templates and leaves them stopped. `motet local status` lists the seats by tenant and role; `motet local logs --tenant acme --role worker` reads one.

```bash
# Start all services (writes tls/ when missing so redis-tls can start).
# Pulls ghcr.io/motet-ai/<image>:v<version> (public, no login) when the image is not local;
# --build rebuilds from this tree. A pre-release version builds its images from the tree
# and rebuilds them when the requirements or image Dockerfiles changed since the last build.
# Then warms acme's Core worker seat; --no-warm skips that.
motet local up

# Check status
motet local status

# View logs
motet local logs --follow

# Open the local management UI (includes MCP Servers)
motet local manage

# A tenant's MCP servers, then the log of its running MCP server seats
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" "$MOTET_API_URL/api/v1/mcp/servers?tenant_id=acme"
motet local logs --tenant acme --role mcp_server

# Stop services
motet local down
```

## Reload after a change

### Reloading API and worker code

Compose mounts the repo into the API, the platform worker and the seat templates, and every seat inherits the mount. After changing runtime Python, restart the stack: `local restart` restarts the Compose services, parks every running seat but each tenant's own Valkey (data, not code) and warms acme's again; the other seats are made again with the new code when next needed.

```bash
motet local restart
```

### Bundle hot iteration

For rapid bundle development, prefer the CLI hot deploy workflows:

```bash
motet bundle hot-deploy .
```

On the local stack it copies the bundle into `.motet/hot_deploy/` in the checkout, which the platform and every seat mount at `/tmp/imf_dev`, so a seat made later has it too; then it triggers a worker-side reload and index refresh.

Two things to have in place first:

- **Publish the bundle once.** A bundle whose code runs in a bundle seat hot-deploys onto the image its last publish built, so a bundle that was never published is refused (`has no published worker image; publish it before hot deploying`). Publish it with `motet deploy dir-deploy .`, then iterate with hot deploy. Publish again when its dependencies or its runtime change: hot deploy does not build images.
- **Let the CLI find the stack's Compose file.** It recognises the local stack by `docker-compose.distributed.yml` in the current folder or a folder above it. From a bundle kept outside the Motet checkout, name the file:

```bash
export MOTET_COMPOSE_FILE=/path/to/motet/docker-compose.distributed.yml
motet deploy dir-deploy .        # once, and again when dependencies or the runtime change
motet bundle hot-deploy .
```

Without it the CLI treats the stack as a remote one and syncs over Mutagen, which the local stack's read-only mount refuses.
 Against another stack (or with `--containers`) it syncs into each target container over Mutagen instead (`--sync mutagen`). Watch mode is on by default, so edits redeploy as you save; `--no-watch` runs once. Linting is skipped by default for speed — pass `--lint` when you want the deploy checks before pushing.

## See what the stack is doing

### Debug mode

The local stack is a developer stack and starts with debug mode on: its Compose file sets `MOTET_STACK_KIND=developer` and `MOTET_DEBUG_MODE=true`. Debug mode serves the debug API to a platform admin: one command's metadata, data and result, routing decisions, and stored traces. A production stack started with `MOTET_DEBUG_MODE=true` refuses to start. [Debug mode](./observability-debugging.md#debug-mode-developer-stacks) lists the routes.

### Task flow visualization

Manage (`http://localhost:8000/manage`) shows a run's Task Flow under **Activity › Runs**, to an organization's admin (`acme-admin`) for that organization and to `motet-admin` for any. See [Tasks and their flow](./observability-debugging.md#tasks-and-their-flow).

### Logging

Structured logging with correlation IDs:

```python
import structlog
logger = structlog.get_logger(__name__)

logger.info(
    "operation_started",
    operation="my_operation",
    param1=value1,
    correlation_id=correlation_id
)
```

### Tracing

The local stack's Compose file turns tracing on for its services (`MOTET_TRACE_ENABLED=true`); on another stack, set it in the services' environment, not your shell.

**Features**:

- Distributed command tracing
- Cross-worker trace correlation
- Performance profiling
- Trace visualization

**View Traces**: traces are served by the debug routes, so sign the CLI in as `motet-admin`; an organization's admin is refused ("Debug routes need the platform role").
```bash
# List traces
motet traces list

# Show trace
motet traces show --trace-id <id>
```

### Metrics

Prometheus metrics available at `/metrics`:

```bash
# View metrics
curl $MOTET_API_URL/metrics

```

## Run the tests

### Unit tests

```bash
# Run all unit tests, in parallel (tests that use Valkey reach it on localhost:6379)
pytest tests/unit/ -n auto

# Run specific test file
pytest tests/unit/test_agents_api.py

# Run with coverage
pytest --cov=motet tests/unit/
```

### Integration tests

```bash
# Run integration tests in Docker
docker-compose -f tests/docker-compose.test.yml run --rm test-runner
```

### E2E tests

```bash
# Run end-to-end tests through the Docker test environment
docker-compose -f tests/docker-compose.test.yml run --rm test-runner
```

## Code quality tools

### Formatting

The tree is not formatted with Black or isort, and CI does not enforce style. Do not run a formatter over `motet/`: it rewrites files you did not change. flake8 is set to 120 columns for local use.

### Linting

CI holds the tree to file headers, flake8's bug class (`uv run flake8 --select=F,E9 .`) and two ratchets: the mypy error count and the count of broad `except` handlers that neither raise nor log at warning level or above. Style formatting is not enforced. Run the checks before you push.

### Pre-commit hooks

The same checks as hooks (headers, `mcp--` names, the flake8 bug class and the swallowed-exception ratchet on commit; the mypy ratchet on push):

```bash
uv run pre-commit install
uv run pre-commit install --hook-type pre-push
```

## Common development tasks

### Adding a new command

Put it in a bundle under `commands/`, decorate it with `@motet.command`, and deploy with `motet bundle hot-deploy .`. The loader registers it; nothing in the runtime needs editing. [Building your first command](./building-your-first-command.md) walks through it.

If you are working on Motet itself and adding to `motet/core/commands/builtin/`, you must also add the module to `COMMAND_MODULES` in `motet/core/commands/command_modules.py`. That list is the only thing that registers built-in command types, and omitting it fails at runtime with "Unknown command type" while your unit tests still pass.

### Adding a new tool

Same split. In a bundle, `@motet.tool` in `tools/*.py` registers as `{namespace}.{name}`. In the runtime, tools live in `motet/core/tools/builtin/` and register with the tool registry. See [Tools reference](./tool-ecosystem.md).

### Adding a new workflow

Workflows are YAML, not Python. Add a `.yaml` file under a bundle's `workflows/` directory and deploy; it is namespaced as `{bundle_id}.{workflow_id}`. See [Build a workflow](./building-workflows.md).

## The limits

- The local stack is for development and evaluation. A production deployment of your own is not documented (`hello@motet.dev`).
- Starting Redis, Postgres, workers, and the API as host processes is unsupported.
- The local stack starts with debug mode on, because it is a developer stack.
- Connecting your own machine to a stack so agents can work on it is a separate job: [Connect your machine as a device](./connect-your-machine-as-a-device.md).

## Where to go next

- [Building your first command](./building-your-first-command.md): a hands-on tutorial
- [Connect your machine as a device](./connect-your-machine-as-a-device.md): let agents work with files and programs on this machine
- [Build a workflow](./building-workflows.md): steps in YAML
- [Observability & Debugging](./observability-debugging.md): logs, traces and a run's Task Flow
- [Troubleshooting Guide](./troubleshooting-guide.md): when the stack does not come up
