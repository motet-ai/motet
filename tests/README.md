# Motet - Testing

## Test lanes

| Lane | What runs | Typical command |
|------|-----------|-----------------|
| **A — Unit (local)** | Fast tests, no Docker stack | `pytest tests/unit/ -v` |
| **B — Docker integration (CI default)** | Unit + integration in Compose with Redis, Postgres, Keycloak. The `test-runner` command uses `-m "not distributed"`. | `cd tests && docker compose -f docker-compose.test.yml run --rm test-runner` |
| **C — Full stack / distributed E2E** | Tests marked `@pytest.mark.distributed` dispatch to real Taskiq workers (`--profile workers`). Native chat uses in-process ASGI + `WorkerReadinessService`; a few suites still need `MOTET_DISTRIBUTED_STACK_HTTP_URL`. | See [TESTING_GUIDE.md](./TESTING_GUIDE.md); `--profile workers` + optional embedding env for artifact/RAG. |
| **D — Live local models** | Gated GGUF smoke suite for all configured local models: chat/stop behavior plus capability-scoped structured output, tool use, and thinking controls. | `MOTET_RUN_LOCAL_MODEL_TESTS=1 MOTET_LOCAL_MODEL_DIR="$(pwd)/models" pytest tests/local_models/ -s` |
| **E — Live onboarding samples** | The onboarding docs' curl and Python samples run against a running local stack: the quick start's health, chat and Python samples, the streaming page's clients, every chat stream frame against the stream reference, and (with a deploy credential) the first-command tutorial's publish and execute. The static checks and the no-stack tutorial runs are in lane A (`tests/unit/docs/`). | `MOTET_DOCS_LIVE=1 MOTET_JWT_TOKEN=<token> pytest tests/docs_live -m docs_live -o addopts=`; add `MOTET_DOCS_LIVE_DEPLOY_TOKEN=<sa_ token with deploy rights>` for the tutorial publish |

Lane B is **not** the same as full E2E: it matches CI and skips distributed tests by default.

Lane A needs no Redis. A unit test whose code reaches Redis patches the client factory (usually `motet.core.distributed.redis_manager.get_sync_redis_client`) with `tests/fixtures/memory_redis.MemoryRedis`. A test that runs a decorated command through `_do_execute` or `execute` pins the whole manager instead with `pin_redis_manager(monkeypatch, redis)` from the same module: the decorator's error path writes a sticky task-control key through the manager's clients, and a partial patch lets that write reach the Redis named by `MOTET_REDIS_URL`. Extend the fixture when a test needs another command; unknown commands raise `AttributeError`. Use `MemoryRedis` for every Redis fake; the test image has no other.

**Valkey gateway:** the stack runs `valkey-gateway` in `enforce` mode. `tests/integration/test_valkey_gateway_inventory.py` connects through it as leased seats (`MOTET_VALKEY_GATEWAY_URL`) and checks every key family in `motet/core/valkey_gateway/inventory.py`. The runner itself is the platform and uses Valkey directly.

**Compose:** Run integration tests from the `tests/` directory (project name `motet_test`) so services resolve (`redis`, `postgres`, `keycloak`) on the `motet_test` network. Using a different project name or `docker compose run --no-deps` without attaching that network breaks Redis/DNS.

Services do **not** set `container_name:` (#126) — names are compose-project-prefixed (`motet_test-redis-1`, …) so concurrent compose projects (e.g. parallel app-builder test gates) do not collide. Prefer `docker compose ps -q <service>` or service DNS on the compose network over fixed container names.

**From a git worktree:** the runner mounts the worktree at `/app`, and its `.git` is a file naming a directory on the host, so git cannot read the repository inside the container. The tests that ask git about the repository (`tests/fixtures/repo_git.py`, `require_repo_git`) skip there with that reason; they run in the unit suite on the host and in a runner started from the main checkout. To run them from a worktree, mount the main checkout's `.git` at its host path: `docker compose -f docker-compose.test.yml run --rm -v /path/to/main/.git:/path/to/main/.git:ro test-runner`.

## Quick Start

### Run All Tests (Integration + Unit)
```bash
# From the tests/ directory (same as CI)

# FIRST TIME ONLY: Build the image
docker compose -f docker-compose.test.yml build test-runner

# Then run tests (FAST - no rebuild needed)
docker compose -f docker-compose.test.yml run --rm test-runner
```

### Run Specific Tests
```bash
# API tests only (FAST - uses existing image)
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/integration/api/ -v

# Unit tests only (can run locally without Docker).
pytest tests/unit/ -v

# Specific test file
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/integration/api/test_commands_api.py -v

# Specific test
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/integration/api/test_commands_api.py::test_deploy_command_success -v
```

### Run Artifact RAG E2E With Embeddings
Start the optional embedding server, then run the full
upload -> derivation -> indexing -> chat/citation artifact RAG path:

```bash
docker compose -f docker-compose.test.yml --profile workers up -d embedding-server

docker compose -f docker-compose.test.yml run --rm \
 -e MOTET_EMBEDDING_TOPOLOGY=sibling \
 -e MOTET_EMBEDDING_ENDPOINT=http://embedding-server:8091 \
 test-runner python -m pytest tests/integration/test_artifact_rag_e2e.py -q
```

The artifact RAG E2E tests intentionally skip in default runs when
`MOTET_EMBEDDING_ENDPOINT` is not set. Use these commands for the full
embedding-backed validation lane.

### Run the Memory Evaluation
Layer 1 runs every memory scenario against the real embedding model and
Valkey Search, with no model calls, and compares with the committed baseline.
It needs the embedding server:

```bash
docker compose -f docker-compose.test.yml --profile workers up -d embedding-server

docker compose -f docker-compose.test.yml run --rm --no-deps test-runner \
 python -m pytest tests/evaluation/memory/test_memory_eval_layer1.py -q -s
```

Without the embedding server the test skips (`MOTET_MEMORY_EVAL_REQUIRED=1`
makes that a failure). Layer 2 runs real agent turns and is opt-in
(`MOTET_MEMORY_EVAL_LIVE=1`). See [evaluation/memory/README.md](./evaluation/memory/README.md).

### Run the OpenAI-Compatible Facade Suites

Three suites cover the facade at increasing depth. The first two run in lane B:

```bash
# HTTP contract: flag gating, auth, per-credential policy, error envelopes,
# session mapping. No workers, no inference.
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/integration/api/test_openai_compat_api.py -v

# Real command bodies: model_inference / model_stream execute in-process
# against the deterministic mock adapter, with real Redis stream frames.
# Includes hosted_tools allowlist round-trip (forced mock tool call + real
# core.tools_list via tool_execution).
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/integration/api/test_openai_compat_worker_e2e.py -v

# Agent mode: MotetStack / agent_turn path, turn-aggregated usage, conversation
# chaining via previous_response_id (in-process nested invoker).
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/integration/api/test_openai_compat_agent_e2e.py -v
```

The third is lane C: it dispatches to a real Taskiq worker, which is the only
way to cover tokens crossing a process boundary as encrypted stream frames.

```bash
docker compose -f docker-compose.test.yml --profile workers up -d worker-1

docker compose -f docker-compose.test.yml run --rm \
 -e MOTET_DISTRIBUTED_STACK_HTTP_URL=http://localhost:8000 \
 test-runner python -m pytest \
 tests/integration/api/test_openai_compat_distributed.py -v
```

The distributed suite skips itself when no worker has registered as ready, so
forgetting the profile reports a skip rather than a timeout.

### Native Chat Worker Suite (Lane C)

Native `/api/v1/chat` (SSE, WebSocket, memory, events, health, `core.math_eval`)
uses the same `--profile workers` gate. Fixtures live in
`tests/integration/conftest.py` (`isolated_async_redis`, `ready_workers`,
`native_chat_client`). Compose `mock-small` replies `You said: <prompt>` — assert
the echo, not live-model essays. Live-provider CoT/tool checks are
`tests/integration/reasoning/test_reasoning_live.py` (not `@distributed`; skip on mock).

```bash
docker compose -f docker-compose.test.yml --profile workers up -d worker-1

docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest \
 tests/integration/streaming/test_sse_streaming.py \
 tests/integration/streaming/test_websocket_streaming.py \
 tests/integration/events/test_event_delivery.py \
 tests/integration/reasoning/test_reasoning_integration.py \
 tests/integration/test_health_monitoring.py \
 tests/integration/test_distributed_system_full.py \
 tests/integration/memory/test_memory_integration.py \
 -v --override-ini="addopts="
```

### When to Rebuild

**Only rebuild when**:
- Locked dependencies changed (`docker/locked/test.txt`, exported from `uv.lock`)
- Service Dockerfiles (under `docker/images/`) changed
- First time running tests
- Dependencies are broken

```bash
cd tests

# Rebuild the image
docker compose -f docker-compose.test.yml build test-runner

# Or force rebuild everything
docker compose -f docker-compose.test.yml build --no-cache
```

### Clean Up
```bash
cd tests
docker compose -f docker-compose.test.yml down -v
```

## 🚨 IMPORTANT: Always Use Docker for Integration Tests

**NEVER run integration tests directly** with `pytest tests/integration/` - this causes:
- Hanging pytest processes
- Resource conflicts
- Missing dependencies (Keycloak)
- Inconsistent test results

See **[TESTING_GUIDE.md](./TESTING_GUIDE.md)** for full documentation.

## Test Organization

| Path | What it holds |
|---|---|
| `README.md` | This file (quick reference) |
| `TESTING_GUIDE.md` | Complete testing documentation |
| `conftest.py` | Shared pytest configuration |
| `unit/` | Unit tests (run locally): `core/`, `interfaces/`, `evaluation/` and more |
| `integration/` | Integration tests (Docker only): `api/` (with its `conftest.py`), `distributed/`, `memory/` and more |
| `evaluation/` | Evaluations scored against a committed baseline: `memory/` (layer 1 in Docker, layer 2 opt-in with a real model) |
| `local_models/` | Gated live GGUF tests (`MOTET_RUN_LOCAL_MODEL_TESTS=1`) |
| `docs_live/` | Gated onboarding samples against a live stack (`MOTET_DOCS_LIVE=1`) |
| `e2e/` | End-to-end tests (Docker only) |

## Test Services (Docker)

The test environment uses different ports than the distributed environment:

| Service | Test Port | Distributed Port |
|---------|-----------|------------------|
| Redis | 6479 | 6379 |
| PostgreSQL | 5532 | 5432 |
| Keycloak | 8180 | 8080 |

This allows both environments to run simultaneously without conflicts.

## Common Commands

All `docker compose` examples assume the **`tests/`** working directory (`cd tests`).

```bash
cd tests

# First time: Build the image (takes 2-3 minutes)
docker compose -f docker-compose.test.yml build test-runner

# Run all tests (FAST - reuses existing image)
docker compose -f docker-compose.test.yml run --rm test-runner

# Run with verbose output
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/ -vv

# Run with coverage
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/ --cov=motet --cov-report=html

# Run specific test pattern
docker compose -f docker-compose.test.yml run --rm test-runner \
 python -m pytest tests/integration/api/ -k "test_auth" -v

# Run and keep services running (for debugging)
docker compose -f docker-compose.test.yml up test-runner

# Clean up everything
docker compose -f docker-compose.test.yml down -v
rm -rf../logs/../traces/../htmlcov/

# Rebuild only when requirements change
docker compose -f docker-compose.test.yml build test-runner
```

## Documentation

- **[TESTING_GUIDE.md](./TESTING_GUIDE.md)** - Complete testing guide with troubleshooting
- **[../AGENTS.md](../AGENTS.md)** - Agent instructions including testing requirements

## Test Development Workflow

1. **Write test** in appropriate directory (`unit/`, `integration/api/`, etc.)
2. **Run in Docker**: `cd tests && docker compose -f docker-compose.test.yml run --rm test-runner`
3. **Review results** in Docker logs
4. **Iterate** by updating test and re-running
5. **Clean up**: `cd tests && docker compose -f docker-compose.test.yml down -v`

## Troubleshooting

### Tests Hanging?
```bash
# Kill local pytest processes
pkill -9 -f pytest

# Always use Docker instead
cd tests && docker compose -f docker-compose.test.yml run --rm test-runner
```

### Port Conflicts?
The test environment uses ports 6479, 5532, 8180 to avoid conflicts with the distributed environment (6379, 5432, 8080).

Both environments can run simultaneously.

### OAuth/Auth Tests Failing?
These tests skip automatically when Keycloak is not configured. In Docker, Keycloak starts automatically (~40 seconds to initialize).

## More Information

See **[TESTING_GUIDE.md](./TESTING_GUIDE.md)** for:
- Service configuration details
- Environment variables
- Test patterns and fixtures
- Comprehensive troubleshooting
- Best practices
- CI/CD integration
