## Package: observability

**Distributed observability infrastructure** with comprehensive logging, metrics, and tracing for distributed AI operations.

### Purpose
- **Distributed Logging**: Structured logging across distributed workers with correlation
- **Comprehensive Metrics**: Prometheus metrics for distributed commands, workers, and system health
- **Distributed Tracing**: Trace distributed command execution across multiple workers
- **Performance Monitoring**: Monitor distributed system performance and bottlenecks

### Components
- `logging.py`: Logger initialization: JSON (`setup_logging`, the traceback in the line's `exception` field) and the console variant (`setup_console_logging`: plain tracebacks, optional `quiet_events`). Both chains end in `motet.log_safety.RedactingRenderer`: tracebacks carry frames and the exception, never local variables, and a URL's password shows as `***`. `PER_OPERATION_DEBUG_EVENTS` names the debug lines written once per encrypt, registry entry or health tick, which a Firecracker seat leaves off its serial console unless `MOTET_LOG_LEVEL` is set.
- `metrics.py`: Prometheus counters/histograms/gauges (tools, models, circuits) in each process's own registry. `/metrics` serves the API process's registry; what a seat or worker records here stays in that process. The fleet's model and tool call totals on `/metrics` come from the command audit record (`motet/core/audit/totals.py`).
- `trace_store.py`: JSONL/Redis trace storage and retrieval APIs, pruned to `MOTET_TRACE_RETENTION_HOURS` (24) and `MOTET_TRACE_MAX_TRACES` (5000).
- `tracing.py`: Lightweight tracer/get_tracer helper.
- `seat_logs.py`: seat logs the Firecracker hosts keep in S3: one tenant's lines in a window (`read_seat_logs`, with its seat runs merged as lifecycle lines), the newest lines of its seats from their hosts (`live_seat_logs`, seconds behind), the retention pass and a deleted tenant's purge. `command_may_have_lines` says which audit rows can have lines under their command id (a failed command, a tool call, a bundle's own command), so Manage offers a logs link only there.
- `seat_logs_local.py`: a local stack's seat logs: Docker seats' per-seat files under `MOTET_SEAT_LOGS_DIR`, served through the S3 transport's calls and labelled from each seat's `meta.json`.
- `platform_alerts.py`: the hosted stack's `alerts` service. Every 30 s it reads the alarm counters and the platform members' status from the platform Valkey and mails the operator's alert list when an alarm rose, the `/health` platform line is not `ok`, fewer members are live than run for 2 minutes, or Valkey does not answer. It needs nothing but Valkey and the mail server.
- `alert_mail.py`: the alert list (`MOTET_ALERT_EMAILS`) and mail server (`MOTET_SMTP_*`), sending, and `AlertBook`, which mails a condition when it opens, every 6 hours while open and when it clears. Standard library only: the OVH hosts run the same file as `motet-alert` from their host check.
- `log_content.py`: which content lines (a bundle's, an MCP server's, a workspace command's output) a read shows, through the access check (`screen_lines`), and opening the shown ones, which seats store sealed under the tenant's key (`open_lines`; the sealing is `motet/core/seat/log_seal.py`).

### Implemented
- Structured logging via structlog with contextvars (`trace_id`).
- `/metrics`: request and sign-in metrics, platform state, alarms, the audit ingest, and every organization's model and tool call totals from the audit record.
- Trace storage to JSONL and Redis; API and CLI to list/show.
- Platform and host alerts by email to a fixed list (`MOTET_ALERT_EMAILS`).
- Seat logs: `GET /api/v1/logs` and `GET /api/v1/logs/live`, `motet logs [--follow]`, Manage **Logs** (Live); 14-day default retention per tenant. A local Docker stack keeps the tenant channel in `.motet/seat-logs` (`seat_logs_local.py`).

```python
from motet.core.observability.seat_logs import read_seat_logs

page = read_seat_logs("acme", since=t0, until=t1, source="bundle", limit=200)
for line in page["lines"]:
    print(line["time"] if "time" in line else line["t"], line["seat"], line["line"])
```

### Planned
- Distributed tracing (OpenTelemetry) integration and exporter config.
- Request correlation across components; tracing for event bus/durable path.
- Grafana dashboards expansion and alert rules per SLOs.

