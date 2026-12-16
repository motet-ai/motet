# Observability & Debugging

For a developer or an operator finding out why a turn or a command went wrong. Five things are available: structured logs, Prometheus metrics, the task flow from the audit record, traces, and, on a developer stack, a debug API. Logs, metrics and the task flow are on by default; tracing is not.

## What each one answers

| Component | Purpose | Access |
|-----------|---------|--------|
| **Structured logs** | JSON events with task and command IDs | stdout / `motet local logs` |
| **Metrics** | Prometheus counters and histograms | `/metrics` |
| **Trace store** | JSONL traces, replayable | `motet traces` |
| **Task flow** | A task's commands, graph and timing (metadata) | `motet audit task`, Manage › Activity › Runs |
| **Debug API** | A command's data and result, routing stats (developer stacks) | `/api/v1/debug/*` (platform admin) |

## Start from the symptom

**A command never runs.** Almost always readiness or routing, not a lost message. Check `motet workers readiness` first, since a warming-up worker accepts nothing. Then confirm some worker of the tenant serves the command's component (its `serves` list): a routing failure names the component and tenant it looked for. `motet audit list --command-type your_command` shows whether it was dispatched and where it ran.

**Execution is slow.** Traces are the right tool, because the interesting question is which span dominates. Enable the trace store, reproduce, and read it with `motet traces show`. The trace, or the run's flow in `motet audit task <task_id>`, shows whether the time is in tools, in the model provider or in waiting for a worker. Across every organization, `motet_model_call_duration_seconds` and `motet_tool_call_duration_seconds` on `/metrics` show whether a provider or a tool has slowed down.

**Commands fail in production.** Filter logs by `task_id` rather than grepping for ERROR, so you get the whole causal chain instead of the last line. `motet audit task <task_id>` names the failed step, its error class and what it acted on; on a developer stack, `GET /api/v1/debug/commands/{command_id}` returns the input that produced the failure.

**Memory grows or workers get OOM-killed.** Check pool type first: `fork` pools carry a full interpreter per child, so a fleet sized for `asyncio` will not fit. `dmesg | grep -i oom` confirms a kill. Large command payloads are the other common cause — command data crosses a queue, so passing a large blob between commands costs memory in both.

**Workers restart repeatedly.** Look for a single command type in the logs before each restart. A worker dying on the same command is usually a memory ceiling or a bundle loading a large model, not a fault in the worker.

## Logs

Motet logs through `structlog`, so every line is a structured event rather than a formatted string:

```python
import structlog
logger = structlog.get_logger(__name__)

logger.info(
    "operation_started",
    operation="my_operation",
    param1=value1,
    correlation_id=correlation_id,
    command_id=motet.command_id,
    task_id=motet.task_id
)
```

Include `command_id` and `task_id` and you can follow one request across every worker that touched it. This is the highest-value habit on the page, because a distributed failure is usually not visible in any single worker's logs.

The built-ins log that a command started and finished. They cannot log *what your command decided and why* — that part is yours to write, and it is what you will want at 3am.

### Seat logs

On hosted seats, what your tenant's seats print is kept for you and readable in Manage (**Activity › Logs**), with `motet logs`, or through `GET /api/v1/logs`:

- a hosted bundle's own output: anything its code writes with `print`, `logging` or an uncaught traceback, tagged with the command that was running;
- MCP server output (an OAuth failure, a bad configuration, a crash);
- workspace commands (`core.code_shell` and `core.skill_shell`): the command line, its exit code and its output;
- the seats' lifecycle: when a seat started (from the tenant's own snapshot or cold), hibernated or stopped, and why;
- connections the platform refused (`source` `egress`): a seat whose code reached for an address its egress rules do not allow gets a line naming the address and port, instead of only a timeout.

```bash
motet logs --since 30m --source bundle
motet logs --command 5f0c1a2b-... --json
motet logs --role mcp_server --follow
```

Lines reach the store within about a minute and are kept for 14 days unless your tenant sets `seat_log_retention_days` (3 to 90). `--follow` (and **Live** in Manage) reads the window from the store, then asks the seats' hosts for new lines every two seconds, so you see a bundle's output a few seconds after it prints (`GET /api/v1/logs/live`, polled with the `last_t` it returns). Secrets the seat read from the vault are masked as `***`. What a bundle, an MCP server or a workspace command prints (sources `bundle`, `mcp`, `workspace`) belongs to the person whose command produced it, so log identifiers and outcomes from your bundle, not people's data. A user sees the lines of their own commands. A tenant admin sees the tenant's runtime, host and egress lines and the output of their own commands; another person's output only inside a case that covers them, or with a reason for one command (`motet logs --command <id> --reason "..."`), each recorded in Audit, and never when the organization's admin data access is off. The rest is counted as `withheld`. A bundle or MCP server that dies leaves one line with its exit code or signal and its exception type, never the message. An audit row in Manage links to its command's lines when the command can have any: a failed command, a tool call, or a bundle's own command (model calls write none).

A local stack (`motet local up`) keeps the same tenant lines for its Docker seats in the checkout's `.motet/seat-logs` and serves them through the same Logs page, `motet logs` and `/api/v1/logs` (including `--follow`). It has no operator channel: a container's own output is in `motet local logs` (or `docker logs <container>`).

## Tasks and their flow

Every command is in the audit record: its type, task, parent, worker, timing, status and error class, and what it acted on by name (the tool, the workflow or the model, and the agent loop round that issued it). Never its data or result. That is enough to see where a task stalled or failed, on every stack, without debug mode:

```bash
motet audit tasks                  # recent tasks, one row each (last 24 hours)
motet audit tasks --started-by core.agent_turn   # only the tasks an agent turn started
motet audit task task-123          # its commands in order, with what each acted on
```

```bash
GET /api/v1/audit/tasks                 # recent tasks (?root_command_type=core.agent_turn: what started them)
GET /api/v1/audit/tasks/{task_id}       # commands, the flow graph and a summary
```

A person sees their own tasks, an organization's admin the organization's, and a platform admin any organization's. A task's rows arrive within a few seconds of the work.

A model call names the provider and model it actually used, and each tool call the agent loop round that issued it.

Manage's **Activity › Runs** page lists the same tasks ("Started by" narrows them to one starting command type), and **Task Flow** draws one as a graph with per-command timing, worker and error. A resumable command that released its slot shows `status=suspended` (purple, waiting) on the same node, with its resume epoch once it has resumed. Cancel applies to a task still in flight.

## Metrics

Prometheus metrics are collected without configuration and served at `/metrics`:

```bash
curl $MOTET_API_URL/metrics
```

What it serves is the API's own metrics, the platform's state, and every organization's model and tool calls:

```bash
# HTTP and auth (the API process)
motet_requests_total
motet_request_latency_seconds
motet_auth_attempts_total
motet_auth_latency_seconds

# The platform
motet_platform_heartbeat_age_seconds
motet_platform_members_live
motet_platform_members_missing_commands
motet_platform_lane_inflight
motet_alarm_total
motet_audit_ingest_pass_ms
motet_audit_ingest_last_pass_age_seconds

# Model and tool calls, across every organization
motet_model_calls_total{provider,model}
motet_model_call_errors_total{provider,model}
motet_model_call_duration_seconds{provider,model}   # histogram
motet_tool_calls_total{tool}
motet_tool_call_errors_total{tool}
motet_tool_call_duration_seconds{tool}              # histogram
```

The model and tool figures are added up from the command audit record as the platform reads it in, so they trail the calls by a few seconds. A call counts once it has ended; a failed call counts as an error too. `tool` is a core tool's name (`core.http_get`), an MCP server (`mcp.github`), a bundle (`roundtable`) or `workflow`, not each tool of a server or bundle. The figures carry no organization, person or task: for one organization's calls, or one run, read the run's flow (`motet audit task <task_id>`) or the turn's `usage` and activity frames.

```promql
# Model calls taking longer than 30 s, per provider, over the last 10 minutes
sum by (provider) (rate(motet_model_call_duration_seconds_count[10m]))
  - sum by (provider) (rate(motet_model_call_duration_seconds_bucket{le="30"}[10m]))
```

A tool whose calls keep failing trips its circuit breaker in the seat: the seat logs `circuit_breaker_opened` and refuses the tool's calls for a while, and those refused calls count in `motet_tool_call_errors_total`, so a breaker that opens shows as that tool group's errors rising.

To record your own from runtime code, get the live registry and use `prometheus_client` directly — `motet.core.observability.metrics` exposes typed helpers such as `observe_tool_latency` and `increment_tool_errors` rather than generic metric constructors. Bundle code cannot import the registry; it reports through structured logs and `motet.stream_event`.

```python
from prometheus_client import Counter
from motet.core.observability.metrics import get_registry

my_counter = Counter(
    "my_command_total", "My command executions",
    registry=get_registry(),
)
my_counter.inc()
```

Passing the registry is the part that matters. A metric created without it will not appear on `/metrics`.

## Tracing

There are two independent tracing systems, and confusing them wastes an afternoon.

### Motet's own trace store

This is what `motet traces` reads. It writes JSONL traces to disk or Redis and is **off by default**:

```bash
export MOTET_TRACE_ENABLED=true
export MOTET_TRACE_DIR=traces          # file backend (default)
export MOTET_TRACE_BACKEND=file        # or "redis"
export MOTET_TRACE_REDIS_URL=...       # when backend is redis
export MOTET_TRACE_RETENTION_HOURS=24  # traces older than this are removed
export MOTET_TRACE_MAX_TRACES=5000     # beyond this, the oldest go first
```

```bash
motet traces list                      # recent traces
motet traces show --trace-id <id>      # one trace as JSONL
motet traces watch                     # follow live
motet traces replay                    # re-run a recorded trace
```

Use this for local debugging. It needs no collector, and `replay` is the fastest way to re-run a failing turn without reproducing the conditions by hand.

### OpenTelemetry

Separately, spans can be exported to an OTLP collector. Also **off by default**:

```bash
export MOTET_OTEL_ENABLED=true
export MOTET_OTEL_EXPORTER=otlp        # otlp|memory
export MOTET_OTEL_OTLP_ENDPOINT=http://localhost:4318
```

Turn this on when you have somewhere to send spans. Motet does not ship a Jaeger or Zipkin container, so a collector is yours to run.

Traces are hierarchical: a request is a trace, each command is a span, and tool calls, memory operations, and model inference are spans beneath it.

```mermaid
graph TB
    T[Trace - Request]
    T --> C1[Span - Command 1]
    T --> C2[Span - Command 2]
    T --> C3[Span - Command 3]
    C1 --> TE[Span - Tool Execution]
    C1 --> MO[Span - Memory Operation]
    C1 --> MI[Span - Model Inference]
    C2 --> CC[Span - Child Command]
```

## Debug mode (developer stacks)

A stack is a developer stack or a production one (`MOTET_STACK_KIND=developer` or `production`; unset is production). Debug mode exists only on a developer stack; a production stack started with `MOTET_DEBUG_MODE=true` refuses to start. On a developer stack:

```bash
export MOTET_STACK_KIND=developer
export MOTET_DEBUG_MODE=true
```

Debug mode serves the debug API to a platform admin, which reads a command's decrypted data and result while its working state lasts (5 to 60 minutes, by the command's timeout); it does not change what is recorded or how long. On a production stack, a step's inputs and result are read through a case, never through debug mode.

```bash
GET /api/v1/debug/commands/{command_id}   # one command's metadata, data and result
GET /api/v1/debug/routing/stats            # routing decisions
GET /api/v1/debug/traces.json              # stored traces
GET /api/v1/debug/traces/{trace_id}.json
```

```python
import os

import requests

# One task's flow from the audit record (any stack)
response = requests.get(
    f"{os.environ['MOTET_API_URL']}/api/v1/audit/tasks/task-123",
    headers={"Authorization": f"Bearer {os.environ['MOTET_JWT_TOKEN']}"},
)
flow = response.json()
```

## The limits

- `/metrics` counts model and tool calls across every organization, without an organization label, and has no other per-command metrics. For one organization's or one run's commands use the task flow (`motet audit task`), and for worker state use `motet workers health`.
- Motet ships no Grafana dashboards. Point Grafana (or any Prometheus-compatible tool) at `/metrics`.
- Tracing is off by default, both the trace store and OpenTelemetry, and Motet ships no Jaeger or Zipkin container: a collector is yours to run.
- Bundle code cannot import the metrics registry. It reports through structured logs and `motet.stream_event`.
- The audit record and the task flow hold what a command acted on by name, never its data or result. Reading those takes debug mode, which exists only on a developer stack, or a case on a production one.

## Where to go next

- [Troubleshooting Guide](./troubleshooting-guide.md): specific failures and their fixes
- [Cases and support requests](./cases-and-support-requests.md): reading a step's inputs and result on a production stack
- [Errors and retries](./errors-and-retries.md): what an error `code` means to a client
- [Worker System & Routing](./worker-system-routing.md): why a command is waiting for a worker
