# Configuration Reference

For whoever runs a Motet stack, on a laptop or a server: the configuration options commonly used in development and deployment. Configuration is primarily via environment variables with the `MOTET_` prefix. Some worker/exec/MCP knobs are read directly from the environment; the authoritative field list for the Pydantic settings model is `motet/core/config.py`. Where the variables go on a local stack is in [Local Development Setup](./local-development-setup.md), and the ones to change before anyone else uses a stack are in [Secure your stack](./secure-your-stack.md).

The sections are in alphabetical order.

## How settings are read

Motet validates configuration on startup. This is runtime code:

```python
# Configuration is validated via Pydantic
from motet.core.config import get_config

config = get_config()  # The process's settings, built and validated once
```

A `MOTET_*` variable Motet does not know is ignored rather than rejected, so a misspelled name has no effect and no error.

## Artifact store

```bash
MOTET_ARTIFACT_STORE_BACKEND=redis           # redis|s3
MOTET_ARTIFACT_STORE_S3_BUCKET=              # Required when backend=s3
MOTET_ARTIFACT_STORE_S3_PREFIX=artifacts
MOTET_ARTIFACT_RAG_ENABLED=true              # Chunk and index uploads and tool output so agents can search and read them; false turns it off for the stack
MOTET_ARTIFACT_STORE_S3_SSE=                 # empty|AES256|aws:kms (raw video objects)
MOTET_ARTIFACT_STORE_S3_SSE_KMS_KEY_ID=      # KMS key id or alias when SSE is aws:kms
```

## Authentication & security

```bash
# API Authentication
MOTET_API_KEY=your-api-key                   # API key authentication

# JWT Authentication
MOTET_JWT_PUBLIC_KEY_PEM=                    # JWT public key (PEM)
MOTET_JWT_JWKS_URL=                          # JWKS URL
MOTET_JWT_JWKS_CACHE_TTL_SECONDS=300        # JWKS cache TTL
MOTET_JWT_ALG_ALLOWLIST=RS256               # Allowed signature algorithms; RS256 alone, so a token signed with the public key as an HS256 secret never verifies
MOTET_JWT_LEEWAY_SECONDS=0                   # JWT leeway
MOTET_JWT_ISSUER=                            # JWT issuer
MOTET_JWT_AUDIENCE=                          # JWT audience

# Keycloak OAuth
MOTET_KEYCLOAK_CLIENT_ID=                    # OAuth client ID
MOTET_KEYCLOAK_PUBLIC_URL=http://localhost:8080  # Public Keycloak URL
MOTET_KEYCLOAK_APP_URL=                      # The stack's own address (scheme and host; the local stack sets its own): where an accepted invitation lands and what mail to people links to
MOTET_KEYCLOAK_PEOPLE_CLIENT_ID=motet-people # Service account the API changes an organization's people with
MOTET_KEYCLOAK_LANDING_CLIENT_ID=motet-welcome  # Keycloak client an accepted invitation lands on
MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET=         # Its secret (API only); unset, roles are changed in Keycloak
MOTET_KEYCLOAK_PLATFORM_CLIENT_ID=motet-platform  # Service account of the platform workers' people sweep
MOTET_KEYCLOAK_PLATFORM_CLIENT_SECRET=       # Its secret (platform workers only); unset, the sweep is skipped
MOTET_PEOPLE_SWEEP_DROP_REMOVED=false        # true: the sweep also ends the membership of removed people

# Identity Mapping
MOTET_JWT_SUB_CLAIM=sub                      # Subject claim
MOTET_JWT_ROLES_CLAIM=roles                 # Roles claim
MOTET_JWT_TENANT_CLAIMS=tid,org,tenant,tenant_id,org_id,organization  # Tenant claim names (fallback order)
MOTET_JWT_ORGANIZATION_CLAIM=organization             # Canonical organization claim
MOTET_JWT_PROJECT_CLAIMS=project_id,project  # project claim keys
MOTET_DEPLOYMENT_ENVIRONMENT=development    # local|development|test|staging|production
MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS=false # Dev mode headers
MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS_IN_NON_DEV=false # Explicit non-dev escape hatch
MOTET_TRUSTED_PROXY_CIDRS=127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16  # Peers whose X-Forwarded-For the rate limiters believe (nginx); a direct caller's is ignored

# Multi-Tenancy
MOTET_TENANT_ID_MAP_JSON=                    # Tenant ID mapping (JSON)
MOTET_TENANT_ENFORCE_MEMORY_FILTER=false     # Enforce memory filter
MOTET_TENANT_ENFORCE_TRACE_FILTER=false      # Enforce trace filter

# Rate Limiting & HTTP hardening
MOTET_RATE_LIMIT_PER_MINUTE=300              # Rate limit per minute
MOTET_RATE_LIMIT_WINDOW_SECONDS=60           # Rate limit window
MOTET_RATE_LIMIT_BACKEND=memory              # memory|redis
MOTET_AUTH_FAILURE_LIMIT_PER_MINUTE=10       # Failed JWT/service-account attempts per window (an expired, validly signed JWT is not one)
MOTET_AUTH_FAILURE_WINDOW_SECONDS=60         # Failed-auth throttle window
MOTET_SECURITY_HEADERS_ENABLED=true          # Emit CSP/HSTS/basic security headers
MOTET_SECURITY_HEADERS_CSP=                  # Override default Content-Security-Policy. /redoc also adds worker-src 'self' blob: so ReDoc search can run.
MOTET_SECURITY_HEADERS_HSTS_MAX_AGE_SECONDS=31536000  # HSTS max-age
MOTET_SECURITY_HEADERS_HSTS_INCLUDE_SUBDOMAINS=true   # Add includeSubDomains to HSTS
MOTET_SECURITY_HEADERS_HSTS_PRELOAD=false    # Add preload to HSTS
MOTET_DOCS_URL=https://docs.motet.dev        # Where the sign-in page's Docs link, /help and /llms.txt point
MOTET_CORS_ALLOWED_ORIGINS=                  # Comma-separated; empty = same-origin only
MOTET_CORS_ALLOW_CREDENTIALS=false
```

## Circuit breakers

```bash
# Circuit Breaker Settings
MOTET_BREAKER_TOOL_FAILURE_THRESHOLD=5      # Tool failure threshold
MOTET_BREAKER_TOOL_RESET_TIMEOUT_SECONDS=30.0  # Tool reset timeout
MOTET_BREAKER_MODEL_FAILURE_THRESHOLD=5     # Model failure threshold
MOTET_BREAKER_MODEL_RESET_TIMEOUT_SECONDS=60.0  # Model reset timeout

# Provider SDK clients (OpenAI, Anthropic): how long one request waits, and the SDK's own retries
MOTET_MODEL_REQUEST_TIMEOUT_SECONDS=120.0   # Per-request timeout (the SDK default is 600 s)
MOTET_MODEL_SDK_MAX_RETRIES=2               # SDK retries of a retryable failure
```

## Conversation analysis

```bash
# Opt-in cheap pin. Unset inherits the turn's provider/model.
# MOTET_ANALYSIS_MODEL=gpt-6-luna
# MOTET_ANALYSIS_PROVIDER=openai
```

Analysis is turned on **per agent**, by the `conversation_analysis` turn hook rather than by an enable flag. `core.default` sets it to `core.conversation_analysis`; `core.motet_admin` leaves it unset. The hook itself is local: skip, lightweight, and the empty default dimension list make no model call. LLM dimensions (`intent`, `context`, `complexity`, `tone`, `user_profile`) are opt-in; when one runs it inherits that turn's provider and model — the same pair `core.spawn_agents` sub-agents inherit — unless `MOTET_ANALYSIS_MODEL` is set. A model pin without a provider keeps the turn's vendor; set `MOTET_ANALYSIS_PROVIDER` only to send analysis to a different one. Pin `analysis_model` / `analysis_provider` on the command data to override both for a single call.

Those two variables are the only analysis settings.

## Distributed system configuration

```bash
# Redis
MOTET_REDIS_URL=redis://localhost:6379/0
MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL=redis://localhost:6379/1
MOTET_VALKEY_CLIENT=redis                    # Application client (redis-py). glide needs the `glide` dependency group, which no image installs (the process refuses to start without it); Taskiq and Pub/Sub stay on redis-py
# MOTET_VALKEY_GLIDE_TIMEOUT_MS=30000        # GLIDE per-command timeout (ms)
# MOTET_VALKEY_GLIDE_INFLIGHT=128            # Concurrent GLIDE commands per process

# Command Serialization
MOTET_REDIS_COMMAND_SIZE_THRESHOLD_BYTES=0   # command data stored apart from its message; 0=always
MOTET_REDIS_COMMAND_COMPLEX_OBJECT_THRESHOLD=5000  # command data with objects past this many characters is stored apart

# Events
MOTET_EVENTS_ENABLED=true

# Function discovery index at worker boot
MOTET_FUNCTION_DISCOVERY_TENANT_WAIT_SECONDS=15   # Tenant seat: wait for the platform to publish the tenant index copy before materializing it

# Bundle command placement / loop watchdog
MOTET_BUNDLE_THREAD_POOL=0                   # Dedicated threads for non-core commands (bundle stubs, proxies); 0 = match --max-async-tasks
MOTET_LOOP_WATCHDOG_THRESHOLD_MS=400         # Missed heartbeat before command_blocked_loop
MOTET_LOOP_BLOCKING_TRACE=false              # A diagnostic for a measured run: log every blocking Valkey wait on a worker's loop by call site (loop_blocking_valkey)

# Platform worker (run with --max-async-tasks 192 --receiver motet.core.workers.platform_lanes:LaneReceiver)
MOTET_PLATFORM_WAKE_SLOTS=128                # Slots of --max-async-tasks for seat wakes (core.ensure_*); the rest serve control work
MOTET_PLATFORM_LEASE_TTL_SECONDS=6           # Each platform member's lease (lock:platform:member:<member>); a member whose lease lapses is swept by the others
MOTET_PLATFORM_RECLAIM_IDLE_SECONDS=30       # How long a role entry sits unclaimed before a live platform member reclaims it
```

## MCP configuration

```bash
# MCP Integration
MOTET_MCP_ENABLED=false                      # Enable MCP
MOTET_OPERATOR_MCP_SERVERS=config/operator_mcp_servers.yaml  # The operator's servers the deploy and local up publish as mcp bundles

# Every MCP server (stdio, HTTP start_server, remote) runs in an MCP server seat of its own; no setting picks another way
MOTET_MCP_INITIALIZE_TIMEOUT_SECONDS=120     # Stdio: seconds per stdout read waiting for initialize JSON-RPC (5–600; heavy MCPs may need 180)
MOTET_MCP_WATCHER_POLL_TIMEOUT_SECONDS=      # Optional; default max(300, N_services×MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS+120)
MOTET_MCP_PER_SERVICE_INIT_TIMEOUT_SECONDS=240 # Per-service init cap used by the poll default above
MOTET_MCP_REMOTE_ALLOW_DOMAINS=              # Remote MCP servers: comma-separated hosts allowed; empty allows any public host
MOTET_MCP_REMOTE_DENY_DOMAINS=               # Remote MCP servers: comma-separated hosts refused
MOTET_MCP_REMOTE_ALLOW_PRIVATE=false         # true accepts http and private addresses for a remote MCP server (a local stack's own servers only; a production stack refuses to start with it)
MOTET_MCP_TENANT_SERVERS_MAX=20              # MCP servers an organization may add (by URL and from an image)
MOTET_MCP_SERVER_HTTP_LISTEN_TIMEOUT=60      # HTTP start_server: seconds a seat waits for its server to listen
```

## MCP configuration file

An MCP server is an `mcp` bundle: a manifest whose `name` is the server id, and a `server.yaml` with the server's settings ([Package an MCP server as a bundle](./mcp-integration.md)):

```yaml
# server.yaml
transport: "stdio"                      # stdio | http | streamable-http
exec_image: "motet-weather-mcp:local"   # required; publish pins it by digest
command: "mcp-weather"                  # required
args: []
env:
  ACCUWEATHER_API_KEY: "${ACCUWEATHER_API_KEY}"
call_timeout_seconds: 60                # a worker's wait for one tool call (default 60)

# Instance sharing and lifecycle
state_model: "stateless"
credential_scope: "project"
visibility: "project"
lifecycle_duration: "permanent"
```

`config/operator_mcp_servers.yaml` holds the operator's servers under `services:`: each entry is a `server.yaml` plus its `service_id` and an optional `x-build` image recipe. The deploy and `motet local up` publish each entry as an `mcp` bundle; an organization runs only the `mcp` bundle versions it installed.

## Memory configuration

```bash
# Memory Backend
MOTET_ENABLE_MEMORY=true                      # Enable memory
MOTET_MEMORY_BACKEND=inmemory                # inmemory|redis
MOTET_REDIS_URL=redis://localhost:6379/0      # Redis URL
MOTET_MEMORY_TTL_SECONDS=                     # Memory TTL (optional)

# Memory Tags
MOTET_MEMORY_SHORT_TERM_TAG=stm               # Tag on conversation rows (episodes)
MOTET_MEMORY_TOOLS_STARTING=false            # core.memory_store and core.memory_recall in every turn's tools (else pinned on memory intent)

# Vector Memory (facts are indexed in Valkey Search)
MOTET_ENABLE_VECTOR_MEMORY=false             # Enable vector memory
MOTET_EMBEDDING_MODEL=google/embeddinggemma-2                   # The stack's one embedding model (memory, transcript records, artifact chunks, the tool catalog); needs a known dimension and a memory floors entry
MOTET_EMBEDDING_TOPOLOGY=sibling             # sibling (default; needs MOTET_EMBEDDING_ENDPOINT) | in_process (local development)
MOTET_EMBEDDING_ENDPOINT=http://embedding-server:8091  # Required for sibling; the lifecycle/deployer publishes catalog vectors here

# Valkey Search (memory index)
MOTET_MEMORY_VECTOR_VALKEY_INDEX=           # Index name (default in valkey_vector_store.py)
MOTET_MEMORY_VECTOR_VALKEY_PREFIX=          # Key prefix (default in valkey_vector_store.py)

# Retrieval
MOTET_ENABLE_EMBEDDING_CACHE=true            # Enable embedding cache
MOTET_ENABLE_RESULT_CACHE=false             # Enable result cache
```

## Model configuration

Registered providers and flagship ids: [Supported models](./supported-models.md). Local key setup: [Quick Start](./quick-start-guide.md#model-api-key).

```bash
# Model Provider (stack default: Anthropic Claude Haiku 5.5; any provider via override)
MOTET_MODEL_PROVIDER=anthropic               # mock|openai|anthropic|gemini|moonshot|deepseek|xai|meta, or a model endpoint's name
MOTET_MODEL_NAME=claude-haiku-5-5            # Model name

# Provider-Specific. The *_API_KEY settings are the platform's own keys, set on the API and
# the platform's processes: an organization's calls use its own key (**Model keys** in Manage,
# /api/v1/providers) and fall back to these only when its provider policy allows it.
# Seats never hold them; they ask the API for one when they need it. Only the MOTET_
# names are read: a vendor variable such as OPENAI_API_KEY in the host environment is ignored.
MOTET_OPENAI_MODEL_NAME=gpt-6-luna
MOTET_ANTHROPIC_MODEL_NAME=claude-haiku-5-5
MOTET_OPENAI_API_KEY=your-openai-key
MOTET_ANTHROPIC_API_KEY=your-anthropic-key
MOTET_GEMINI_API_KEY=your-gemini-key
MOTET_MOONSHOT_API_KEY=your-moonshot-key     # when using moonshot/kimi-k3
MOTET_DEEPSEEK_API_KEY=your-deepseek-key     # deepseek-v4.1-flash / deepseek-flash; also deepseek-v4-flash / deepseek-v4-pro
MOTET_XAI_API_KEY=your-xai-key
MOTET_META_API_KEY=your-meta-key             # muse-spark-1.3
MOTET_SDK_CLIENT_CACHE_SIZE=256              # Provider SDK clients kept per SDK in a worker (least recently used dropped)

# Opt-in live adapter capability matrix (incurs provider spend).
# Default picks one canary per provider: newest release month, then cheapest input price.
# MOTET_LIVE_ADAPTER_MATRIX=1
# MOTET_LIVE_ADAPTER_CASES=deepseek:deepseek-v4-pro,openai:gpt-5.5

# Reasoning (Kimi K3 always thinks when selected; effort low|high|max)
MOTET_ENABLE_THINKING=false
MOTET_REASONING_EFFORT=medium                # none|low|medium|high|xhigh|max
MOTET_HISTORY_TOKENS=100000                  # Conversation history a turn sends, in tokens (less where the model's limits are lower)
```

Your own model servers and gateways ([Model endpoints](./model-endpoints.md)), set on the API and the platform's processes:

```bash
MOTET_MODEL_ENDPOINTS_FILE=                  # The settings file; unset reads config/model_endpoints.yaml when it exists
MOTET_MODEL_ENDPOINT_PRIVATE_RANGES=         # Private ranges endpoints may be in, as CIDR:port, comma separated (none by default)
```

## Observability

```bash
# Logging
MOTET_LOG_LEVEL=INFO                         # Log level: DEBUG|INFO|WARNING|ERROR

# OpenTelemetry
MOTET_OTEL_ENABLED=false                    # Enable OpenTelemetry
MOTET_OTEL_EXPORTER=otlp                    # otlp|memory
MOTET_OTEL_OTLP_ENDPOINT=                   # OTLP endpoint

# Tracing
MOTET_TRACE_ENABLED=false                   # Record a trace per API request
MOTET_TRACE_RETENTION_HOURS=24              # Remove traces older than this
MOTET_TRACE_MAX_TRACES=5000                 # Keep at most this many traces (oldest go first)

# Debug Mode
MOTET_DEBUG_MODE=false                      # Enable debug mode

# Convenience images (compose / motet local up)
MOTET_IMAGE_REGISTRY=ghcr.io/motet-ai       # Registry prefix for Motet-bearing images (public; no login)
MOTET_IMAGE_TAG=                            # Unset: v<pyproject.toml version>, the release this tree is. `local up` pulls it (a pre-release version builds); `--build` rebuilds from this tree
```

## OpenAI-Compatible API

Serves the OpenAI HTTP API so clients such as Cursor and the OpenAI SDKs can use Motet. Off by default; both model access and hosted tool exposure are deny-by-default, so enabling the flag alone grants nothing. See [API Reference](./api-reference.md).

```bash
MOTET_OPENAI_COMPAT_ENABLED=false                   # Mount the OpenAI-compatible API
MOTET_OPENAI_COMPAT_PREFIX=/v1                      # Mount point
MOTET_OPENAI_COMPAT_DEFAULT_MODE=passthrough        # Mode for credentials without a binding
MOTET_OPENAI_COMPAT_DEFAULT_ALLOWED_MODELS=         # Fallback allowlist; empty denies all
MOTET_OPENAI_COMPAT_HOSTED_TOOLS_ALLOWLIST=         # Tools runnable in hosted_tools mode
MOTET_OPENAI_COMPAT_ALLOW_REQUEST_MODE_OVERRIDE=false  # Honor per-request mode selection
MOTET_OPENAI_COMPAT_MAX_TOOL_ITERATIONS=8           # Hosted tool loop bound
MOTET_OPENAI_COMPAT_AGENT_CLIENT_TOOLS=true         # Honor client-declared tools in agent mode
MOTET_OPENAI_COMPAT_DEFAULT_AGENT_ID=               # Fallback agent id in agent mode (prefer SA agent_id)
MOTET_OPENAI_COMPAT_STREAM_KEEPALIVE_SECONDS=15     # SSE keepalive interval
MOTET_OPENAI_COMPAT_SESSION_TTL_SECONDS=604800      # Response-id / fingerprint record lifetime
MOTET_OPENAI_COMPAT_INFER_SESSION=true              # Rejoin conversations via transcript fingerprints (agent)
MOTET_OPENAI_COMPAT_SESSION_BANNER=every            # Visible session footer: off | first | every
MOTET_OPENAI_COMPAT_SESSION_BANNER_GUARD=true       # Ask the model to preserve banners when summarizing
MOTET_OPENAI_COMPAT_FORCE_THINKING=false            # Force thinking for CAP_REASONING models
MOTET_OPENAI_COMPAT_FORCE_THINKING_EFFORT=medium    # Default effort when force_thinking applies
```

## Reasoning configuration

An agent turn runs one loop, so there is no strategy to select between.
`MOTET_REASONING_EFFORT` is listed under [Model configuration](#model-configuration). The turn gate can
skip tools on greetings:

```bash
MOTET_TURN_GATE_SKIP_SIMPLE=true             # Greetings and acks skip the tool loop
MOTET_TURN_SUSPEND_WAITS=1                   # Suspend long turn waits (model, tools, spawn). Default on for local compose, hosted workers and seats. Set 0 or off to park.
MOTET_WORKFLOW_SUSPEND_WAITS=1               # Suspend workflow step waits (do / level join). Default on for local compose, hosted workers and seats. Set 0 or off to park. Domain PAUSED (handback / elicitation / operator) is unchanged.
```

Per-request behavior is set on the request rather than the environment: see
[Reasoning](reasoning.md) for forcing a `no_tools` reply,
and the [Agents reference](agents-reference.md) for per-agent tuning.

The agent loop also has two spend rails. Round count alone lets a
tool-heavy turn keep calling the model until `max_iterations` (100 by default)
even after the transcript is already huge. These stop the turn on what it
spends instead:

```bash
MOTET_AGENT_MAX_COST_USD=2.50           # Stop when accumulated model cost hits this. 0 disables.
MOTET_AGENT_MAX_PROMPT_TOKENS=500000    # Stop when accumulated uncached prompt tokens hit this. 0 disables.
```

The prompt-token limit counts the prompt tokens each model call did not read
from the provider's cache. A turn resends its whole history on every call, and
cache reads are priced at a fraction of the input rate.

An agent can set its own `max_cost_usd`, `max_prompt_tokens` and
`max_model_calls` on `AgentConfig` (`0` turns its dollar or prompt-token limit
off). A chat request can lower them for its turn in `overrides`
(`max_cost_usd`, `max_prompt_tokens`, `max_model_calls`; `temperature` too):
each must be a positive number, and the turn takes it only when it is under the
agent's value or the default, so a request never raises or removes a limit.
The same keys in a request's `context` are dropped. The agent's
`max_iterations` (a request cannot set it), the 600-second command timeout and
the organization's daily and monthly budgets always apply, and so do the
daily and monthly limits per person a tenant admin sets in Manage › Cost ›
Budgets (each person's and each service-account token's own spend).
`core.spawn_agents` children take the same limits as a turn of the default
agent (100 rounds, `MOTET_AGENT_MAX_COST_USD`, `MOTET_AGENT_MAX_PROMPT_TOKENS`,
no tool-time limit), so a child can carry out a coding task. Each child has
its own limits, so a spawn of eight can spend up to eight times a turn's
cost limit; the organization's budgets still apply. A child that hits a limit returns
`incomplete` and does not write a Continue checkpoint — Continue is for
the user turn, not a sub-agent.

## Seats and isolation

On a deployed stack a tenant's commands run in that tenant's seats (one microVM, one role, one tenant). These settings decide what a seat may reach and when it is released. The ones marked *host agent* are read by `motet-firecracker` on the host, not by the stack's `.env`. Defaults are the code's; a deployed stack's Firecracker hosts set the modes to `enforce`, so a deployed stack enforces unless you set otherwise.

```bash
# Valkey gateway (motet/core/valkey_gateway): every seat's Valkey traffic passes through it as the seat
MOTET_VALKEY_GATEWAY_MODE=log                # off | log | enforce. Code default log (refusals recorded, nothing dropped); local compose log; the deployer renders enforce
MOTET_VALKEY_GATEWAY_PROCESSES=1             # Gateway processes on a host, 1 to 64. More than 1: a parent hands each connection to its organization's process, so a host serves more in all (one organization stays on one core). Not with off. Code default 1; local compose 1; the deployer renders 8 (about 0.7 GiB of memory a host, against about 0.2 GiB for one)
MOTET_SEAT_REDIS_GATEWAY=1                   # Deployer: run the gateway on every Firecracker host and point seats at it; on unless 0
MOTET_VALKEY_GATEWAY_FLEET_LISTEN=           # host:port of a second listener for the platform's processes (fleet:<tenant> logins); the deployer sets the host's mesh address when it has one

# Host agent (motet-firecracker)
MOTET_FC_EGRESS_POLICY=log                   # off | log | enforce. Code default log; the deployer sets enforce. Egress is by role: worker seats reach the internet, MCP server and workspace seats DNS and the internet only; IMDS, the host agent and private ranges are denied to all
MOTET_FC_GUEST_VAULT_RESOLVE_URL=            # Required: where a seat reads the vault (/api/v1/vault/resolve) with its own tenant's lease. The deployer points it at the stack's public HTTPS URL, or at the API on the host's own address for a stack without a public name
MOTET_FC_GUEST_REDIS_GATEWAY_URL=            # Set by the deployer: the gateway address seats get as their Redis URL
MOTET_FC_GUEST_DEVICE_RELAYS=                # Set by the deployer: each device relay's broker port (host:port,...) a device broker seat dials; without it a host starts no broker seat

# User grants: a signed statement of which user a command is for. A seat verifies it before running the command, and the vault before resolving a credential on that user's behalf
MOTET_USER_GRANT_MODE=enforce                # off | log | enforce; off when unset; the local Compose stack and the deployer set enforce. A tenant's domain record may set its own (motet tenants domain provision --user-grant-mode)

# Idle release
MOTET_TENANT_IDLE_TTL_SECONDS=1800           # Platform default idle TTL: a tenant with no running command this long has its seats released (its workers first, then its MCP server seats); the next command wakes them. 0 disables the sweep. Per tenant: --idle-ttl-seconds at provision
```

Seats hold no database credential and are never handed one. The modes above are what separate scoping from enforcement: the local Compose stack runs plain tenant workers with the gateway in `log` and grants off; a deployed Firecracker stack runs seats with every mode `enforce`. See [Isolation and encryption](./isolation-and-encryption.md#compute-isolation-seats).

## Tool configuration

```bash
# Devices (the API hands the first two to a device at registration; the relay reads the third)
MOTET_DEVICE_RELAY_PUBLIC_ADDRESS=           # The device relay's public host:port (TLS); registration answers 503 without it. Local compose: localhost:6393; a deployed stack: <public name>:6393
MOTET_DEVICE_RELAY_CA_FILE=                  # PEM of the CA the relay's certificate is verified with, when the stack has its own
MOTET_DEVICE_RELAY_CERTIFICATE_WAIT_SECONDS=30  # The relay: how often it looks for its certificate files before it listens (a renewal loads at the next ping round)

# Developer docs (ops-dashboard HTTP + core.docs_read)
MOTET_DEVELOPER_DOCS_DIR=                    # Override onboarding markdown root (default: docs/developer_onboarding next to the repo / image root)

# Bundle exec (optional config/exec.yaml in the bundle): published catalog may include oci_image_ref, exec_artifact_digest, base_image_stack, requirements_path (bundle-relative).
# requirements_path names a file of plain package requirements (no pip options, URLs, paths or editables); validate records its requirements_sha256 in the catalog.
# A skill workspace runs the bundle's pinned oci_image_ref, or its stack's pinned image when the bundle has none.

# Deployer-worker bundle exec image build.
# When enabled, publish_bundle builds the exec image on the deployer worker for any bundle whose config/exec.yaml declares requirements_path and NO oci_image_ref: its image stack (base_image_stack or runtime_capabilities, else python:3.14-slim; a stack must be CPython 3.14 with pip and venv) plus those packages in /opt/bundle, resolved against the stack's own packages (a conflict fails publish), hash-pinned, wheels only, audited with pip-audit (a HIGH or CRITICAL finding with a fixed version fails publish) and recorded with a CycloneDX SBOM in /opt/bundle.meta. The catalog exec block gets oci_image_ref (image@sha256:...) and exec_build (base image, stack, packages, findings, SBOM hash). Bundle-supplied oci_image_ref always wins. Build failures fail the publish (no half-publish). Runtime workers never build images; only the deployer does. docker/images/bundle-exec-from-requirements/Dockerfile is that build.
MOTET_DEPLOYER_BUILD_ENABLED=true            # true (current early-stage default — flip to false once SaaS deploys with separate CI become common) | false. When true, deployer-worker container needs Docker Engine access (mount /var/run/docker.sock or DinD).
MOTET_DEPLOYER_BUILD_REGISTRY=               # Required when ENABLED=true. Destination registry/namespace for built images, e.g. "registry.example.com/acme". Image is tagged "{registry}/{prefix}-{bundle_id}:{bundle_version}", pushed, then pinned to "image@sha256:..." in the catalog.
MOTET_DEPLOYER_BUILD_REGISTRY_API=http://registry:5000  # Where the stack's own build registry answers the platform worker. Set, a daily job removes the images no package version has named for 7 days (local compose sets it). Leave it empty for a registry of your own: Motet removes nothing there.
MOTET_DEPLOYER_BUILD_TAG_PREFIX=motet-bundle-exec  # Tag prefix used when composing the build image ref. Lowercased and OCI-tag-sanitized.
MOTET_DEPLOYER_BUILD_TIMEOUT_SECONDS=600     # Hard timeout on the docker build subprocess (capped to keep a stuck builder from wedging the deployer worker).
MOTET_DEPLOYER_PUSH_TIMEOUT_SECONDS=300      # Hard timeout on the docker push subprocess.

# Hosted bundles: a bundle with commands or tools is hosted, and so is one whose config/exec.yaml declares worker_requirements_path (a bundle-relative file of plain package requirements). Publish builds its worker image on the deployer worker: its runtime's base (for python3.14 the interpreter alone) plus /opt/bundle, which holds the release's motet-sdk, the SDK's dependencies and those packages, if any, resolved together (a conflict fails publish), hash-pinned, wheels only, audited with pip-audit (a HIGH or CRITICAL finding with a fixed version fails publish) and recorded with a CycloneDX SBOM in /opt/bundle.meta. The catalog exec block gets worker_image_ref (image@sha256:...) and worker_build (packages, findings, SBOM hash, the runtime, the SDK and Python the image holds). Needs MOTET_DEPLOYER_BUILD_ENABLED and MOTET_DEPLOYER_BUILD_REGISTRY.
MOTET_BUNDLE_HOSTING_ENABLED=false           # true | false (default; local compose sets true). Off: validate rejects worker_requirements_path, publish refuses every bundle with commands or tools, and only the platform may publish bundles. Read by the API (validate) and the deployer worker (publish).
MOTET_BUNDLE_REAUDIT_HOURS=24                # Interval of imf.bundles.reaudit (platform worker): every publisher's pinned hosted bundle images and exec images (requirements and skill scripts' packages) are audited again against OSV and the findings recorded on the version; a new fixable HIGH/CRITICAL finding tells the publisher (bundle_audit_findings event). At least 1.
MOTET_BUNDLE_BASE_IMAGE=                     # The bundle-base ref (registry and tag) every bundle runtime's base image is found beside: bundle-base:py3.14-<tag> for python3.14, bundle-base-node:26-<tag> for node26 (local stack: ghcr.io/motet-ai/bundle-base:v<version>, the bases pulled or built by `motet local up`; EC2: <prefix>/bundle-base:<tag>). No image is pulled at the ref itself. Each base's tag aliases a content-addressed digest; python3.14's changes only with the interpreter's pin, so bundle pins survive a platform release.

# When true, publish_bundle hard-fails any catalog row whose exec.oci_image_ref is set but not in name@sha256:<64hex> form. Default false (UI shows a "mutable tag" warning). Recommended true for production / SaaS-shaped deployments. Tier-only bundles (no oci_image_ref at all) are NOT rejected — this gate only catches set-but-mutable refs.
MOTET_REQUIRE_DIGEST_PINNED_PUBLISH=false    # true | false (default). Recommend "true" in prod alongside MOTET_DEPLOYER_BUILD_ENABLED=true so Motet pins automatically when bundles don't.

# Platform image-stack registry.
# A "stack" is Motet's term for the curated base image layer a bundle's exec image is built on top of (analogous to a Cloud Native Buildpacks "stack"). Where it runs (a Firecracker or Docker workspace seat) is the stack's seat backend, a separate setting.
# Four stacks are builtin: python-minimal (pre-pinned to python:3.14-slim), code (pre-pinned to ghcr.io/motet-ai/code-stack:v<version>), python-office, python-browser. Operators register additional stacks or override builtins via env. Settings here are read by the API, the deployer worker, and the validate-time lint.
# Naming: env var "MOTET_IMAGE_STACK_PYTHON_DATA_SCIENCE" registers stack name "python-data-science" (uppercase + underscores → lowercase + dashes). An optional companion "..._DESCRIPTION" sets the human-readable summary shown in the ops UI. Recommend digest-pinned refs (image@sha256:...).
MOTET_IMAGE_STACK_CODE=                      # OCI ref for the code builtin (Python with uv, Node, git, build tools, LibreOffice, Poppler, pandoc: docker/images/code). Local compose sets it to the code-stack service's image; the deployer sets it to the content-addressed code-stack image it pushed.
MOTET_IMAGE_STACK_PYTHON_OFFICE=             # OCI ref for the python-office builtin (LibreOffice + python-docx/openpyxl/pypdf). Empty = unpinned (lint warns; deployer falls back to Dockerfile default). Local build: docker/images/python-office/README.md (tags motet/python-office:dev).
MOTET_IMAGE_STACK_PYTHON_OFFICE_DESCRIPTION= # Optional override for the builtin description string.
MOTET_IMAGE_STACK_PYTHON_BROWSER=            # OCI ref for the python-browser builtin (Playwright + Chromium headless). Empty = unpinned.
MOTET_IMAGE_STACK_PYTHON_BROWSER_DESCRIPTION=
# Operator-defined stacks follow the same pattern, e.g.:
#   MOTET_IMAGE_STACK_PYTHON_DATA_SCIENCE=registry.example.com/motet/python-ds@sha256:...
#   MOTET_IMAGE_STACK_PYTHON_DATA_SCIENCE_DESCRIPTION=Numpy, pandas, scikit-learn

# Workspaces (core.code_shell, core.skill_shell; always on)
MOTET_WORKSPACE_DEFAULT_IMAGE_STACK=python-minimal  # Stack a skill workspace runs on when its bundle's config/exec.yaml names none (the conversation workspace always runs on code)
MOTET_WORKSPACE_RETIRE_TTL_S=604800          # A parked workspace unused this long is forgotten, volume included (seven days)
MOTET_WORKSPACE_MEMORY_TTL_S=86400           # A workspace parked with managed processes keeps its memory this long (Firecracker; 24 hours)
MOTET_VALKEY_MEMORY_TTL_S=604800             # A parked tenant Valkey keeps its memory this long; after it, a wake reloads the AOF (Firecracker; seven days)
MOTET_MCP_SERVER_SNAPSHOT_TTL_S=604800       # A hibernated MCP server seat nobody has called this long is discarded, snapshot and bucket copy included; its next call starts cold (Firecracker; seven days, 0 keeps it)
MOTET_MCP_SERVER_ENTRY_CHECK_INTERVAL_S=7200 # How often the platform checks that an MCP server seat still holds its person's current token; a seat whose token was replaced is discarded (two hours, 0 checks every minute)
MOTET_TENANT_VALKEY_SEAL_KEY=                # Required: seals each tenant Valkey's password in the platform's map; every service that reaches tenants' keys holds it (never the vault master key). local Compose sets a dev value
MOTET_TENANT_VALKEY_TEST_INSTANCE=           # Tests only: every tenant's keys go to this one Valkey and the map is not read (the unit tests use MOTET_REDIS_URL, the Docker test stack redis-tenant)
MOTET_TENANT_VALKEY_SLEEP=0                  # 1: a quiet tenant's own Valkey hibernates, and its gateway wakes it on the next command (Firecracker, or Docker seats with the gateway's control socket)
MOTET_TENANT_VALKEY_SLEEP_GRACE_SECONDS=300  # How long nothing must use a tenant Valkey at its gateway before it may sleep (the platform and the gateway read it)
MOTET_TENANT_VALKEY_WAKE_THREADS=8           # Tenant Valkeys each platform worker wakes at once (1 to 64); wakes past that wait for a thread
MOTET_TENANT_VALKEY_MIGRATE_ASLEEP=1         # 0: the platform's minute pass stops catching up tenants whose Valkey slept through a stored-data migration run
MOTET_TENANT_VALKEY_MIGRATE_BATCH=8          # Tenants that pass catches up at once (each is a resident Valkey while it runs)
MOTET_TENANT_VALKEY_MIGRATE_HOURS=           # UTC hours the pass may run, START-END (1-6; 22-4 wraps past midnight); empty: any hour
MOTET_VALKEY_GATEWAY_WAKE_TIMEOUT_SECONDS=30 # How long a client waits at the gateway for a sleeping tenant Valkey to wake before an ASLEEP error
MOTET_VALKEY_GATEWAY_PARK_SUBSCRIPTIONS=1    # A platform connection that only listens (the API's event streams) is parked while its tenant's Valkey sleeps and subscribed again on the wake; 0 makes a listener keep the Valkey awake
MOTET_VALKEY_GATEWAY_CONTROL_SOCKET=         # The gateway's socket for the host agent's quiesce before a tenant Valkey sleeps; the deployer sets /run/motet-valkey-gateway/control.sock
MOTET_LIFECYCLE_DOCKER_VALKEY_CONTROL_SOCKET= # Docker seats: the same socket, in a volume the platform shares with the gateway (local Compose sets it)
MOTET_LIFECYCLE_DOCKER_VALKEY_GATEWAY_URL=   # Docker seats: redis://<host>:<port>/<db> of the gateway the platform reaches tenant Valkeys through (local Compose: redis://valkey-gateway:6390/1); a parked tenant Valkey sleeps only with this and the control socket set
MOTET_WORKSPACE_STORAGE_GIB=20               # GiB a tenant's kept workspaces may use when its plan names none; past it a new workspace is refused

# Agent Skills (the disk roots are off on hosted stacks and seats, where bundles are the only source)
MOTET_ENABLE_FILESYSTEM_SKILLS=false         # true | false (default; local compose sets true on its workers). On: each turn's skill list also scans the roots below
MOTET_PROJECT_ROOT=                          # Project root whose .agents/skills is scanned (default: the process's working directory). A request cannot choose it
MOTET_SKILL_PATHS=                           # Extra comma- or path-separated .agents/skills roots or skill folders
MOTET_SKILL_CATALOG_MAX_LISTED=40            # Most skills a discovery-mode agent (no skill_ids) lists in its prompt; past it, one line points at core.tools_search

# HTTP Tools
MOTET_HTTP_TOOL_ALLOW_DOMAINS=               # Comma-separated allowed domains
MOTET_HTTP_TOOL_DENY_DOMAINS=                # Comma-separated denied domains
MOTET_HTTP_TOOL_ALLOW_PRIVATE=false          # true lets core.http_get, core.http_post and core.http_get_browser fetch private, loopback and link-local addresses (a stack whose agents fetch its own services); false fetches public addresses only
MOTET_HTTP_GET_MAX_BYTES=5000000             # Most bytes core.http_get reads of one body; it stops there and says so

# Tool Policies
MOTET_TOOL_ALLOWLIST=                        # Comma-separated allowed tools
MOTET_TOOL_DENYLIST=                         # Comma-separated denied tools
MOTET_TOOL_ROLE_POLICIES_JSON=               # Role-based tool policies (JSON)

# Tool invocation / artifact transcripts
MOTET_TOOL_INVOCATION_ARGUMENTS_MAX_BYTES=8192  # Oversized args offload to artifacts
MOTET_STORE_TOOL_ARTIFACTS=true              # Store raw tool payloads when policy allows
MOTET_TOOL_ARTIFACT_ALLOWLIST=               # Tools whose every result is stored (comma-separated; * for every tool). Empty: none
MOTET_TOOL_ARTIFACT_DENYLIST=                # Comma-separated denylist
MOTET_TOOL_RESULT_ARTIFACT_MIN_BYTES=8192    # Auto-offload large results of any tool (respects denylist)
MOTET_TOOL_RESULT_INLINE_MAX_CHARS=262144    # A result whose JSON is longer crosses as a view: head, tail and its artifact id (motet.tools.execute reads it whole). 0: always whole
MOTET_AGENTIC_TOOL_OBSERVATION_MAX_CHARS=8000 # observation_clip=tail budget (the shell tools)
MOTET_AGENTIC_SNAPSHOT_OBSERVATION_MAX_CHARS=48000  # observation_clip=head budget (the default); also one window of a windowed tool
```
