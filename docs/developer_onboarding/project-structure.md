# Project Structure

For someone reading or working in the Motet repository: where each part of the system is in the tree, and how to find a command, an endpoint or a test. Changing the tree is covered by the [Contributing Guide](./contributing-guide.md), and running it by [Local Development Setup](./local-development-setup.md).

The repository's top folders:

```mermaid
flowchart LR
    root[.]
    root --> motet[motet/ - Runtime]
    root --> sdk[motet-sdk/ - Bundle author SDK]
    root --> tests[tests/]
    root --> docs[docs/]
    root --> config[config/]
    root --> docker[docker/]

    motet --> core[core/ - Business logic]
    motet --> interfaces[interfaces/ - HTTP, API, Frontend]
    sdk --> sdkcli[src/motet_sdk/cli/ - the motet CLI]
    sdk --> sdkExamples[examples/bundles/]

    tests --> unit[unit/]
    tests --> integration[integration/]
    tests --> e2e[e2e/]
```

Inside `motet/core/`:

```mermaid
flowchart LR
    core[core/ - Business logic]
    core --> commands[commands/ - Framework + builtin/]
    core --> orchestration[orchestration/ - Turn, scheduling]
    core --> workflow[workflow/ - Workflow definitions and execution]
    core --> mcp[mcp/ - MCP servers]
    core --> reasoning[reasoning/ - The agent loop]
    core --> distributed[distributed/ - Redis, state]
    core --> workers[workers/ - tasks, routing]
    core --> agents[agents/]
    core --> bundles[bundles/]
    core --> checkpoints[checkpoints/]
    core --> tools[tools/]
    core --> memory[memory/]
    core --> models[models/]
    core --> security[security/]
    core --> tenancy[tenancy/]
```

Inside `motet/interfaces/`:

```mermaid
flowchart LR
    interfaces[interfaces/ - HTTP, API, Frontend]
    interfaces --> frontend[frontend/ - Monorepo]
    frontend --> apps[apps/]
    apps --> chatexplorer[chat-explorer/]
    apps --> opsdash[ops-dashboard/]
    frontend --> packages[packages/]
    packages --> client[motet-client/]
    packages --> react[motet-react/]
    packages --> uicommon[motet-ui-common/]
```

## Key paths

- `motet/core/commands/` — command framework (`decorator`, `distributed`) and `builtin/` implementations
- `motet/core/orchestration/` — orchestrator, turn loop, scheduling
- `motet/core/workflow/` — workflow definition, registry, and execution
- `motet/core/distributed/` — redis_manager, state_registry, worker_readiness, tenant_valkeys
- `motet/core/workers/` — taskiq_app, tasks, parent_coordinator, concurrency_primitives, components, routing/
- `motet/core/agents/`, `bundles/`, `checkpoints/`, `conversations/` — agent config, bundle lifecycle, turn suspend/resume, conversations
- `motet/core/reasoning/` — the agent loop (`react/`) and its loop context
- `motet/core/tools/` — the tool registry, discovery and `builtin/` tools; `motet/core/mcp/` — MCP servers and their client
- `motet/interfaces/api/v1/` — auth, commands, workflows; `shared/` for utilities
- `motet/interfaces/frontend/packages/motet-client/` — the API client an app of your own installs (@motet/client)
- `motet/interfaces/frontend/packages/motet-react/` — React hooks on the client (@motet/react)
- `motet/interfaces/frontend/packages/motet-ui-common/` — shared UI library (@motet/ui-common)
- `motet/interfaces/frontend/apps/chat-explorer/` — Chat Explorer (`/chat/`)
- `motet/interfaces/frontend/apps/ops-dashboard/` — operations dashboard (`/manage/`)
- `motet-sdk/` — bundle-author SDK; example bundles under `motet-sdk/examples/bundles/`
- `config/operator_mcp_servers.yaml` — the operator's MCP servers, which the deploy and `motet local up` publish as `mcp` bundles
- `docs/developer_onboarding/` — these guides

## Top-level folders

- **Runtime**: `motet/`
- **SDK**: `motet-sdk/`
- **Interfaces**: `motet/interfaces/`
- **Tests**: `tests/`
- **Documentation**: `docs/`
- **Example bundles**: `motet-sdk/examples/bundles/`
- **Configuration**: `config/`
- **Container images and local services**: `docker/`, `docker-compose.distributed.yml`

## Key directories

### `motet/core/`

**Purpose**: Core business logic and services.

**Key Modules**:

- `commands/`: Command framework and `builtin/` implementations (not under orchestration)
- `orchestration/`: Orchestrator, turn loop, scheduling
- `distributed/`: Redis, state, execution API
- `workers/`: Worker coordination and routing
- `agents/`, `bundles/`, `checkpoints/`, `conversations/`: Agent config, bundle lifecycle, turn suspend/resume, conversation store
- `reasoning/`: The agent loop
- `tools/`, `mcp/`: The tool registry and built-in tools; MCP servers
- `memory/`, `models/`, `artifacts/`, `skills/`: Memory, LLM adapters, artifacts, agent skills
- `security/`, `tenancy/`: Authentication and multi-tenancy
- Also: `cost/`, `embedding/`, `execution/`, `media/`, `rag/`, `registry/`, `observability/`, …

### `motet/core/commands/`

**Purpose**: Command framework and built-in command implementations.

**Key Files / dirs**:

- `decorator.py`: `@motet.command`
- `distributed.py`: Base distributed command class
- `context/` / `motet_namespace.py`: MotetContext and `motet` namespace
- `builtin/`: Built-in commands (agents, memory, model, tool, workflow, schedule, rag, …)

### `motet/interfaces/api/v1/`

**Purpose**: API endpoints (all APIs in v1/).

**Key Files**:

- `auth.py`: Authentication endpoints
- `commands.py`: Command execution endpoints
- `workflows.py`: Workflow management endpoints
- `conversations.py`: Conversations API (list, get, rename, clear, delete)
- `oauth.py`: OAuth endpoints

**Pattern**: All APIs follow `/api/v1/{resource}` pattern.

### `motet/interfaces/frontend/`

**Purpose**: Frontend monorepo (npm workspaces) containing all UI applications and shared packages.

**Structure**:

- `apps/chat-explorer/` — reference chat UI (React + Ant Design X)
- `apps/ops-dashboard/` — operations and admin UI
- `packages/motet-client/` — `@motet/client`, the API client with no UI framework
- `packages/motet-react/` — `@motet/react`, React hooks on the client
- `packages/motet-ui-common/` — `@motet/ui-common`, the shared UI library
- `examples/app-on-motet/` — a sample app with its own sign-in

**`@motet/client`** holds the API calls (chat turns, conversations, approvals, the lockbox, agents, files, memory, workspaces and previews, schedules, support), the chat protocol reducer (`reduceChatEvent`) and the live-turn map (`LiveTurnRegistry`); **`@motet/react`** holds the hooks on it (`useChat`, `useConversations`, `useLiveTurns`). An app of your own installs these two ([Add an agent to your app](./add-an-agent-to-your-app.md)). **`@motet/ui-common`** is the shared package for Motet's own apps: hooks (`useAuth`, `useConversationManager`, `useAttachments`, `useRequestContext`), components (`AuthModal`, `MermaidBlock`, `RenameModal`) and shared types. Both apps import from all three. See [Chat Explorer's code and the shared UI library](./chat-explorer-code.md) for details.

### `tests/`

**Purpose**: Comprehensive test suite.

**Structure**:

- `unit/`: Unit tests
- `integration/`: Integration tests
- `e2e/`: End-to-end tests

## Find a command, an endpoint or a test

### Finding command implementations

```bash
# List the built-in commands
grep -rn "@motet.command" motet/core/commands/builtin/

# Find specific command
grep -rn "def memory_recall" motet/core/
```

### Finding API endpoints

```bash
# List API files
ls motet/interfaces/api/v1/

# Search for endpoint
grep -r "/api/v1/" motet/interfaces/api/v1/
```

### Finding tests

```bash
# Find test for specific module
find tests/ -name "*test_my_module*"

# Run specific test
pytest tests/unit/test_my_module.py
```

## Conventions

### File names

- **Commands**: One module per subject (e.g., `memory_extraction.py`, `schedule.py`)
- **API Files**: Resource names (e.g., `commands.py`, `workflows.py`)
- **Tests**: `test_*.py` prefix
- **Config**: `*.yaml`, `*.yml`

### Core modules

Each core module typically has:

- Main implementation file(s)
- `README.md` with module documentation
- Tests in `tests/unit/` or `tests/integration/`

### API modules

All APIs in `interfaces/api/v1/`:

- One file per resource
- Export `router` (not `*_router`)
- Use `/api/v1/{resource}` prefix
