# Observability

Failures are loud. Worker code does not swallow exceptions: log with context (operation, parameters, `error`, `exc_info`) and re-raise. A bare `except:` that logs nothing is a bug. The one deliberate exception: a turn whose reply already reached the user finishes even when its transcript row did not land (`store_turn_transcript`), and that failure is an error log plus a warning on `finalize_turn`'s envelope, never silent.

## Logging

Structured logging is `structlog` everywhere. A request/trace id is bound via contextvars and rides through the API and workers; distributed logs carry `worker_id` and `task_id`. An API request's log context names the authenticated principal and tenant (the HTTP middleware binds them) and, for a request that acts inside a project, the project it runs in: `with_request_project` binds `project_id` once it has chosen and checked it (`X-Project-Id`, else the token's claim, else `default`; auth-oauth.md). The middleware never binds the token's project claim, so a request sent with `X-Project-Id: staging` logs `staging`, and a tenant or platform route (no project) logs no `project_id`. Work the request hands to a thread (`asyncio.to_thread`, a sync route) copies that context. Correlation across a turn is `task_id` / `command_id` / `conversation_id` — the same ids that appear on the command envelope and `motet.last_metadata`.

**No secrets in log lines.** Importing `motet` runs `motet/log_safety.py` `install()` before any Motet code logs, so the rule holds in every process that runs Motet code (Taskiq workers, the API, the scheduler, seats, migrators, one-shot tools) and in every environment, dev included:

- A traceback carries its frames (file, line, function, the source line) and the exception's type and message, never a frame's local variables. structlog renders plain tracebacks (`plain_traceback`, or `format_exc_info` into the JSON line's `exception` field), and structlog's own Rich and dict formatters are switched to `show_locals=False`, so a `ConsoleRenderer()` with its default formatter, or structlog's unconfigured default, shows no locals either. A process that configures nothing gets structlog's default chain with plain tracebacks.
- The password of any `scheme://user:password@host` URL (`redis`, `rediss`, `postgres`, `postgresql+asyncpg`, `http(s)`, any scheme) shows as `***` wherever it appears in a line: the event, any field or nested value, the exception's message. User name, host, port and path stay. structlog chains end in `RedactingRenderer`, which redacts the rendered line (`setup_logging` and `setup_console_logging` build theirs that way, and the default chain is wrapped); every stdlib `logging` record (redis-py, Taskiq, asyncio, uvicorn) has its message and exception text redacted when it is created; uncaught exceptions on the main thread and in threads print redacted plain tracebacks. A stdlib record whose arguments do not fit its template prints the redacted template and the error type, never the arguments.
- `structlog.configure(processors=...)` appears only in `motet/log_safety.py` and `motet/core/observability/logging.py`, and no Motet or SDK module builds a `ConsoleRenderer` without `exception_formatter` or a locals-capable formatter (`tests/unit/core/observability/test_log_safety.py` scans the source). URLs Motet logs on purpose still go through `redacted_url` (`motet/core/distributed/redis_manager.py`).

## Seat logs

Every Firecracker seat's logs are kept in S3 by its host (the host agent's `seat_logs.py`), in two channels per seat run:

- **Operator**: the seat's console (`seat-N.log`: Firecracker, the kernel and the guest runtime, one serial stream), as it was printed: Motet's own lines only. A bundle process's and an MCP server's output never reach it (or the runtime's structured log, or a Docker container's log); when one dies, the runtime writes one line naming it, its exit code or signal and the type of the exception its output last reported, never the message (`tenant_log.emit_process_exit`), here and on the tenant channel. Only platform operators read it.
- **Tenant**: the lines a tenant may read about its own seats. The guest sends them in batches to its slot's identity server (`POST /log`, written to `tenant-log.jsonl` in the slot directory; only that slot's guest reaches it), and the host sets `tenant`, `seat`, `role` and `host` on every line, so a seat cannot write into another tenant's log. The guest names the `source` (`bundle`: a hosted bundle's own process, its `print`, logging and tracebacks, tagged with the call's `command_id`; `runtime`: among others, one `command <type> failed: <Type> (<public code>)` line for each command that raised on the seat, under its `command_id`; never the exception's message, which can quote the command's input and which the command's owner reads in their own result; `mcp`: an MCP server's stdout lines that are not JSON-RPC and its stderr, in its MCP server seat, with no command; `workspace`: a workspace command's line and output (`core.code_shell`, `core.skill_shell`), written by the calling worker from the workspace seat's answer, under the calling command) and the `stream`; the bundle egress proxy's refused and failed connections are `egress` lines. The host adds `lifecycle` lines (`source: host`): started (from which snapshot, warm or cold), hibernated, quiesce timeout, exited, adopted after an agent restart, stopped, and lines dropped past a cap.

**The guest's console.** The seat unit sends the guest runtime's stdout and stderr to journald, which copies them to the serial console at about 87 KB/s. No thread of the guest waits on it: when stdout is that journal stream (`JOURNAL_STREAM`), the entry replaces `sys.stdout` and `sys.stderr` with one queue that a `console-writer` thread drains (`motet/core/seat/console.py`). Log lines past the queue's cap (`MOTET_FC_CONSOLE_QUEUE_KIB`, 256; `0` turns the queue off) are dropped and counted, and the count is printed where they went missing (`CONSOLE_DROPPED lines=<n>`). The runtime's own lines (markers, bootstrap timings: `_log`) are dropped only past four times the cap. A line that waited a second or more is preceded by `CONSOLE_LAG seconds=<s> queued_kib=<k>`, at most every 10 s: the console's timestamps near it are late by that much. With no `MOTET_LOG_LEVEL` the guest logs at DEBUG without the debug lines written once per envelope encrypt or decrypt, registry entry or health tick (`PER_OPERATION_DEBUG_EVENTS` in `motet/core/observability/logging.py`); an explicit `MOTET_LOG_LEVEL` prints every event at that level. A host agent with `MOTET_FC_GUEST_LOG_LEVEL` set (`DEBUG`, `INFO`, `WARNING` or `ERROR`; the deployer writes `WARNING` unless the deploying shell names another, and an empty value leaves the guest at its own level) names that level in every seat's wake (`log_level`), and the guest moves its console to it for that life before it applies the rest of the wake (`set_console_level` in `motet/core/observability/logging.py`: a floor every logger reads, the root stdlib logger with it), printing `CONSOLE_LEVEL level=<level>`. Each byte a guest writes to its serial console is an exit to the host. At `WARNING` the operator channel holds the runtime's own lines (markers, bootstrap timings, `CONSOLE_*`), Firecracker's and the kernel's, and the guest's warnings and errors; its info and debug lines are not printed anywhere.

**Egress refusals.** In `enforce`, each egress deny rule logs before it drops (`-m limit 6/minute`, burst 5; prefix `mfc-egress s=<slot> r=<role>`, as in `log` mode; `nf_log_all_netns=1` is set whenever a rule logs). The agent follows `/dev/kmsg` from its end (`motet_firecracker.egress_log`), finds the seat in the named slot, and writes a lifecycle line with `source: egress` and `event: egress_refused` (protocol, address, port; in `log` mode, "would be refused under enforce"), at most once a minute per seat and destination.

**Sealed content lines.** A `bundle`, `mcp` or `workspace` line leaves the guest sealed (`motet/core/seat/log_seal.py`): AES-256-GCM under a data key, the data key wrapped under the tenant's key, bound to the tenant, the command, the source and the stream; `line` is empty and the `sealed` field (`v`, the wrapped key `k` and its `i`, nonce `n`, ciphertext `c`) carries the text. A seat that holds its tenant's key lease seals with its own data key (one per seat, replaced hourly): a worker or bundle, media or device seat under the tenant it is assigned (`worker_assignment` tells `tenant_log.set_tenant`). An MCP server seat holds no key: the worker that starts its server hands it a data key in the link's `spawn` (`LinkSpawn.log_key`, `tenant_log.handoff`), so it seals its server's lines and reads nothing else. A workspace seat writes nothing: the calling worker writes the command's line and output (`workspace_seat_client.log_exec`). A content line a process cannot seal is never sent: it is counted, and a `runtime` line says how many were not recorded. Batches are sized for what sealing adds. The host keeps the `sealed` field as it came (bounded) and never holds a key; S3 objects and the live tail carry it. Motet's own lines (`runtime`, `host`, `egress`, `platform`) stay in clear: they are metadata.

Before a tenant line leaves the guest, every value the guest resolved from the vault (`motet.core.security.seat_vault_client`) and the credentials in an MCP child's env are replaced by `***` (`motet/core/seat/tenant_log.py`); the host never sees those values. A line that is not a JSON object with a `line`, or a `source` of `host`, is refused or relabelled by the host. A seat with no tenant (a blank no tenant claimed) has no tenant channel. A guest line may name `bundle`, `mcp`, `workspace`, `egress` or `runtime` as its source; any other becomes `runtime`.

The collector follows each running seat's two files, writes JSON-lines chunks closed at 1 MiB or 30 s, gzips them into an outbox under `<base>/seat-logs/`, and moves the outbox to S3 with one `aws s3 mv --recursive` every 30 s; a failed upload leaves the chunks for the next pass (the outbox keeps at most 512 MiB, oldest first out). A seat's files are read to their end when it stops, before its slot is reused. Objects are `<prefix>/{tenant|operator}/<tenant>/<YYYY-MM-DD>/<seat>/<run start>-<host>-<seq>.jsonl.gz`, one JSON object per line (`t`, `tenant`, `seat`, `role`, `host`, `source`, `stream`, `line`, `command_id` when known, `event` on lifecycle lines). The prefix is `MOTET_SEAT_LOGS_S3`, by default `<MOTET_FC_RUNTIME_S3>/seat-logs`; `MOTET_FC_SEAT_LOGS=0` turns collection off. Caps per seat run: the tenant channel 256 KiB a minute and 32 MiB a run, the operator channel 64 MiB a run (`MOTET_FC_SEAT_LOG_*`); a capped line is counted and the count written as a lifecycle line.

**Live tail.** The host also keeps the newest 2,000 tenant-channel lines of each seat run in memory, each stamped `rt` (when the collector read it, every 2 s), and a stopped run's for 120 s; the agent serves them on `GET /seats/logs?seat_ids=&after=&limit=` (agent token). `GET /api/v1/logs/live` asks the host of each of the tenant's running seats, and of seats that stopped in the last 110 s (`updated_at`), for lines with `rt` after `after` (default a minute ago), keeps only that tenant's, applies the window read's scopes and filters, orders by `rt`, and returns at most `limit` (2,000) of the newest with `last_t` (the newest `rt`, the next `after`), `skipped`, and `unreachable_hosts`. The cursor is the host's receive time: a guest's own `t` can be off after a restore.

**Local stack.** Docker seats keep the tenant channel in files under `MOTET_SEAT_LOGS_DIR` (Compose sets `/app/.motet/seat-logs`, the checkout's `.motet/seat-logs`), used when no S3 prefix is set (`motet/core/observability/seat_logs_local.py`). The Docker seat backend writes `seats/<seat>/meta.json` (tenant, role) and mounts only the seat's `seats/<seat>/inbox` into its container at `/run/motet/seat-log` (`MOTET_TENANT_LOG_DIR`); the guest emitter appends its batches to `tenant-log-YYYY-MM-DD.jsonl` there (16 MiB a day, then counted as dropped), each line with `w`, when it was written. A bundle seat is a pair: the bundle container's init (`motet_sdk.process.init`) appends the process's output to `bundle-output.log` on the pair's socket volume (`MOTET_BUNDLE_OUTPUT_FILE`; the runtime creates the file, mode 0666, and the init moves it aside or empties it past 8 MiB), and the runtime container follows it from its end (`OutputFollower` in `motet/core/bundles/process/launcher.py`) and emits the bundle's tagged lines through the same masking emitter. A workspace container writes no lines (its calling worker does, and a Compose worker, not being a seat, has no tenant channel, so a local workspace command's output reaches the command's result only). A gated workspace's gate does write: the `egress` line of each destination its proxy refused or could not reach goes to that workspace seat's inbox, as it goes to the slot's file from a Firecracker guest. The gate runs the emitter copied flat, with no runtime beside it; a line that is not content needs none (the sealing module is loaded only for a content line), and `tests/unit/seat/test_seat_link.py` sends one from the gate's own file set. `LocalSeatLogStore` serves those files through the S3 transport's calls under the bucket layout's keys, labelling every line with the seat's tenant, seat, role (from `meta.json`, never from the line) and host `local`, so the window read, the live tail (ordered by `w`), retention and a deleted tenant's purge run unchanged. There is no operator channel locally: a container's own output is in `docker logs` (`motet-cli local logs`). Local seats share the checkout mount, so the per-seat inbox is a convention there, not a boundary as a Firecracker slot is. With no S3 prefix and no `MOTET_SEAT_LOGS_DIR`, both read routes answer 503.

**Where the app looks.** The API reads seat logs under `MOTET_SEAT_LOGS_S3`, by default `<MOTET_FC_RUNTIME_S3>/seat-logs`. The deployer writes `MOTET_FC_RUNTIME_S3` to the stack's `.env` at install and on every app deploy, from the env's own settings. With neither, nor a local stack's `MOTET_SEAT_LOGS_DIR`, the routes answer 503 while the hosts go on keeping the logs.

**Reads.** `GET /api/v1/logs` (`motet/core/observability/seat_logs.py`, `motet/interfaces/api/v1/logs.py`) returns one tenant's lines in a window (`since`, `until`: at most 7 days, default the last hour), oldest first across seats, filtered by seat, role, source and command, paged with a cursor (the last line's time and how many lines at that time the page held). It lists the window's day prefixes, skips a chunk uploaded more than 3 minutes before the window, reads chunks in upload order and stops once the page's lines are certain to be the earliest (at most 400 chunks a read; `truncated` says when it stopped there). The tenant's seat runs (`audit.seat_usage`) are merged as `source: platform` lifecycle lines: when a run started (warm, cold or claim, its seconds, size) and how it ended. A user reads only lines of their own commands (command ids from the audit record in the window; no platform lifecycle lines). **Content lines.** `bundle`, `mcp` and `workspace` lines are output of code Motet does not write: content of the person whose command produced it (ADR-0193 decision 9). An admin (a `tenant-admin`, or a platform admin in any tenant, one tenant at a time; a platform admin's read of another tenant is recorded as `api.seat_log_read`) reads every metadata line (`runtime`, `host`, `egress`, `platform`) and the content lines of their own commands; another person's content lines go through the one access check (`motet/core/observability/log_content.py`, item kind `command`, owners from the audit record or, for a command newer than its ingest, its `cmd:meta`): inside an open case covering that person, or with a `reason` when the read names that one `command_id`; under `off`, none. A content line with no command (an MCP server's output, a bundle's startup) has no owner and is read only inside a case scoped to a project. Each person whose lines were read writes one access row (`api.seat_log_content_read`) before the page is returned, and only then are the page's sealed lines opened (`log_content.open_lines`; a line that does not open reads `[this line could not be opened]`); a page counts what it held back (`withheld`, `withheld_why`). A platform admin reads the operator channel (`channel=operator`) too. `motet-cli logs` and Manage's **Logs** page read the same; an audit row whose command can have lines (`may_have_log_lines`) links to them. `motet-cli logs --follow` and the page's Live switch print the window from the store, then poll `/api/v1/logs/live` every 2 s, reaching back 120 s and skipping lines already printed (on the operator channel, which has no live tail, they poll the store).

**Retention.** `imf.seat_logs.retention` (platform worker, every 6 h, under a job lock) deletes tenant channel day prefixes older than each tenant's `seat_log_retention_days` (tenant domain; 0 means `MOTET_SEAT_LOG_RETENTION_DAYS`, 14; held in [3, 90]) and operator channel day prefixes older than `MOTET_SEAT_LOG_OPERATOR_RETENTION_DAYS` (14). An awake tenant's setting comes from the domain listing; a tenant whose Valkey sleeps, and any tenant with logs that the listing did not name, is read from its stored record (`seat_logs.tenant_retention_days`, `stored_retention_days`), never from its Valkey. A tenant with no domain goes by the default, and one whose record cannot be read has nothing of its tenant channel deleted that pass (the report's `unknown`): a delete is not undone. A tenant delete removes the tenant's seat logs in both channels.

## Metrics

Prometheus. `/metrics` serves the API process's own registry (HTTP requests and latency, sign-ins), the platform worker's heartbeat and lanes, alarms, the audit ingest's passes, and the fleet's model and tool call totals. **Call totals** (`motet/core/audit/totals.py`) come from the command audit record, not from the seats: as the ingest writes a tenant's audit batch it folds the batch's final events of model commands (`MODEL_COMMAND_TYPES`, by the provider and model the call resolved) and of `core.tool_execution` (by `tool_group`: a core tool by name, `mcp.<server>`, a bundle id, or `workflow`) with status `completed` or `failed` into counter increments: calls, errors (`failed`), summed milliseconds and one duration bucket. A batch's increments count once its entries are acknowledged, so a batch written again after a failed acknowledgement counts once. A pass adds its increments to one platform hash, `motet:audit:ingest:totals`, in one pipelined write (`audit_totals_write_failed` at warning if it fails; the pass goes on), and `/metrics` renders the hash as `motet_model_calls_total`, `motet_model_call_errors_total`, `motet_model_call_duration_seconds` (histogram) and the `motet_tool_` equivalents. Labels carry no tenant, task or person, so the series count is the models in use plus the tool groups, whatever the number of organizations; seats and workers write nothing for the totals. **What this costs:** the totals trail the calls by the ingest's lag (a pass every 2 s); a platform member that stops between a batch's acknowledgement and the pass's write loses that pass's increments; a label that falls out of use keeps its fields; there is no per-organization figure on `/metrics` (it is in the audit record, `motet audit task`). What a seat or worker records with `motet/core/observability/metrics.py` (tool and model latency) stays in that process's own registry and is not served. A circuit breaker (`motet/core/resilience/breaker.py`) has no metric: opening logs `circuit_breaker_opened` at warning, and the calls it refuses fail, so they count in `motet_tool_call_errors_total`.

`/metrics` is auth-gated when `require_auth_for_ops_endpoints` is set.

**The platform worker's heartbeat.** `/metrics` also exports
`motet_platform_heartbeat_age_seconds` (the freshest platform member's
status row, each written every 2 s from its event loop; -1 with none),
`motet_platform_members_live`, `motet_platform_members_missing_commands`
(live members whose registry lacks a platform command) and
`motet_platform_lane_inflight{lane,worker_id}`, and
`GET /health` carries a `platform` line (`ok`, `degraded` when a live
member lacks platform commands, `stale` past 15 s, `down`; with the
members missing commands and which) and logs `platform_heartbeat_stale`
when it is stale or down and `platform_commands_missing` when a member
lacks commands. The alerts service (Platform alerts, below) mails an age
above 15 s, fewer live members than run, and any member missing commands:
wakes, releases and schedule fires stop while no member runs, and a member
missing `core.ensure_tenant_seat` fails every wake it takes until it is
restarted ([workers-redis.md](./workers-redis.md#the-platform-worker-lanes-and-failover)).

**Registry failures.** A command module that fails to import logs
`command_module_import_failed` (error, once per module and error text;
`stale_module_suspected` when the code changed under the running
process), and a command type a worker does not know logs
`command_type_unknown` with the registry size, the process's boot id and
the failed modules ([commands.md](./commands.md)).

**Alarms.** A condition that lost data, stood a guard down or fell behind, and that nothing else would report, is an alarm (`motet/core/distributed/alarms.py`): one error log line `alarm_<name>` with its facts (the job pass alarms keep their pass line, below), and a counter by label in `motet:alarms:<name>` that `/metrics` exports as `motet_alarm_total{alarm,label}` (a fixed set of series; an alarm never raised reads 0). The alerts service mails any increase. The alarms: `ingest_entries_lost` (label: the stream kind, with the tenant, the key and the number of entries in the log, split into `unread` and `pending`) when a visit of the audit ingest finds entries gone from a stream that were never written, so audit, cost, change-log or seat-usage events are missing from the record; it is raised once for a stream as the visit ends. *Unread*: entries removed before the ingest's consumer group read them, by a stream's cap that trimmed past the group (the loss the caps make possible) or a deletion. The visit tells it from the counts Valkey keeps, read with the entries in the visit's first round trip (`XINFO STREAM`, then `XINFO GROUPS`): the group has a read count, every entry the stream holds is past the group's last delivered id, and more entries were added since that id (`entries-added` less the group's `entries-read`) than the stream holds (`length`); the difference is the number lost. The group's lag does not show a trim (Valkey 8.1 and 9.1 go on reporting a number). The visit's own read sets the group's count right, so a loss is counted once. *Pending*: entries the group had read and could not yet write (a batch waiting out a database outage, when a visit goes on reading up to 500 new entries of a stream each pass) that a cap then trimmed. The visit's takeover of entries idle for two minutes (`XAUTOCLAIM`) drops such an entry from the pending list and names it, and one not yet idle that long comes back from the pending read with no fields; both are counted, and the second is acknowledged whether or not the rest of its batch can be written, so each is counted once, through an outage that goes on. An entry that was written, whose acknowledgement was lost and which a cap then trimmed, is counted too: the number is what may be missing from the record, at most. **Not built:** a count of unread entries lost while the group has no read count (`entries-read` null): before a new group's first read, and after a read that stopped short of the stream's end while another member's unwritten batch sat at the stream's front, until a read reaches the stream's end (G397); `ingest_lagging` (label: the stream kind) when a stream still holds an entry older than 30 s after a pass, so pages that refresh from the record go quiet; `budget_check_failed_open` (label: the tenant) when a budget check could not read the tenant's usage and let the call through ([cost.md](./cost.md)); `tenant_valkey_stale_copy` (label: the tenant) when a tenant Valkey woke on a copy older than its last sleep and was rebuilt from the records; `tenant_valkey_not_answering` (label: the tenant) when a tenant Valkey whose record says it runs did not answer two passes in a row of the answer check, 30 seconds apart (its server died in the guest, its guest hangs, or its VM is gone), which then restarts it on its volume ([seats.md](./seats.md)); `people_sweep_truncated` (no label) when the platform's people sweep listed its cap of 10,000 organizations and more exist, so the rest are not swept; and `platform_job_over_interval` and `platform_job_over_lock` (label: the job) when a periodic job's pass outran its interval or its lock (Periodic job passes, below). A Valkey outage while an alarm is raised keeps the log line and loses only the count.

## Platform alerts

The operator hears about the platform by email. The addresses are a fixed list in the stack's configuration, `MOTET_ALERT_EMAILS` (comma-separated), which the deployer writes into the stack's `.env` from the env's file at install and again on every app deploy. Nothing looks the list up in the operator organization, Keycloak or Postgres: it is read where an alert is sent, so mail still goes out while they are down. The mail server is the stack's `MOTET_SMTP_*`, the one Keycloak sends invitations through ([auth-oauth.md](./auth-oauth.md)); a stack without a list or a mail server sends no alert and its alerts service logs `platform_alerts_no_list`.

The `alerts` service (`motet/core/observability/platform_alerts.py`, the `worker-base` image, one per stack on the main host) checks every 30 seconds:

| Condition | Mailed when |
|---|---|
| `alarm:<name>` | An alarm's counter rose since the last pass; one message per alarm, naming each label that rose and by how much |
| `platform_health` | The `/health` platform line is `stale`, `down`, `degraded` or `unknown` |
| `platform_members` | Fewer platform members are live than the stack runs (`--platform-members`, 2 in the deployed compose file), while the line is `ok` or `degraded`, on every pass for 2 minutes (`MEMBERS_SHORT_SECONDS`): a deploy replaces the members one at a time |
| `platform_valkey` | The platform Valkey does not answer; the other conditions stay as they are until it does |

It reads only the platform Valkey (`read_alarms`, `platform_status`, the functions `/metrics` and `/health` use), so it keeps working while the API, Postgres, Keycloak or the platform workers are down; that is why it is its own process and not a platform job or part of the API. It holds the mail password and the Valkey login and no database, vault or provider credential. The main host's check notices the service itself stopped (`container:alerts`, below).

Every condition is mailed once when it opens (`[<stack>] opened: …`), again every 6 hours while it stays open (`still open`), and once when it clears (`cleared`), which is after it has gone unseen for 10 minutes; an alarm condition is seen on the pass its counter rose. A message the server refused is sent on the next pass. What was mailed, and the counts last seen, are kept in `/var/lib/motet-alerts/state.json` (the `alerts_state` volume), so a restart neither repeats nor misses an alarm; on its first pass it only records the counts. `python -m motet.core.observability.platform_alerts --source <stack> --test` (`docker-compose run --rm alerts … --test` on the host) sends one test message.

The OVH hosts' own check mails the same list (`motet-alert`, [hosting-edge.md](./hosting-edge.md)). The mailer and the open, remind and clear rule are one file, `motet/core/observability/alert_mail.py`, standard library only, which the deployer copies to each host.

**What this costs.** The list is fixed in configuration: a change to who is on call is an edit of the env's file and a deploy (and `host-upkeep` for the hosts). Mail is the only channel: no page, chat message or acknowledgement, and a mail server outage silences every alert. One platform member that stopped is mailed 2 to 3 minutes later, not at once. A message per condition, not per tenant, so a burst of one alarm across tenants is one message and the tenants are in it. The platform members the alerts service expects is the number in the compose file, not what is running. The main host going down, or off the network, is seen only from outside: the alerts service and its host check run on it, so each hosted stack has an uptime monitor on an outside service, kept by the operator, that fetches `https://<stack>/health` every 5 minutes and mails its own copy of the list when it does not answer 2xx (a down notice in about 5 to 10 minutes). Its addresses are typed into that service and can drift from `MOTET_ALERT_EMAILS`, and a stack without one mails nothing when its main host is down.
**Not built:** refreshing the list from the operator organization's platform admins at each deploy (G391).

Token spend is not a metric here — cost aggregation is its own system, [cost.md](./cost.md).

## Periodic job passes

Every pass of the 27 periodic platform jobs (the interval tasks in `motet/core/workers/schedule_tasks.py`) is measured by its wrapper: `platform_job` for the 26 that take a job lock, `reported_job` for `imf.audit.ingest` (`motet/core/workers/job_passes.py`). The interval is the one on the task's own `schedule` label, read once per job; the lease TTL is `platform_job`'s.

A pass writes at most one line, with the same fields whichever it is:

| Event | Level | When |
|---|---|---|
| `platform_job_pass` | info | The pass did work (a count other than its `saw` and `deferred` ones is not zero), or its lease or minimum gap skipped the firing |
| `platform_job_pass` | error | The pass failed: the job raised (`error_type` is the exception's class; the exception is re-raised unchanged) or returned `status: "error"` (`error_type` `error_status`) |
| `platform_job_pass_over_interval` | warning | The pass took longer than the job's interval: the next firing finds the lease held and skips. The `platform_job_over_interval` alarm (label: the job), which the alerts service mails |
| `platform_job_pass_over_lock` | error | The pass took longer than its lock TTL: the lock expired under it and another pass could start beside it. The `platform_job_over_lock` alarm (label: the job), mailed the same way |

Fields: `job` (the task name), `outcome` (`ran`, `skipped`, `failed`), `duration_ms`, `interval_s`, `lock_ttl_s` (null for the ingest), `reason` (a skip's), `error_type` and `error` (a failure's, the message cut to 300 characters), `status` (the job's own when it is not `success`, `skipped` or `error`, such as the reconcile's `unknown`), `counts` (the counts in the job's result that are not zero: a number as is, a list's length, a dict of numbers summed, a mapping of items its size; the catalog projection's per-family reports as `family.key`), and `saw`, `did`, `deferred` (the sums of the counts the job names as only looked at, as left for a later pass, and the rest). A job names its `saw` and `deferred` counts on its decorator (`platform_job(..., saw=("checked",), deferred=("skipped",))`). A pass that ran, did no work and finished within its interval writes no line, nor does a firing the job skipped by its own configuration (a backend that observes no host, tenant Valkeys that do not sleep).

Every job also writes `platform_job_summary` every 5 minutes (`SUMMARY_SECONDS`) per platform member, at the end of the first pass past the window: `window_s`, `passes`, `ran`, `skipped`, `failed`, `worked` (passes that did work), `median_ms`, `worst_ms`, `over_interval`, `over_lock`, `interval_s`, `lock_ttl_s`, `skip_reasons` (reason to count) and `counts` (each count's total over the window). An idle job that fires every 2 seconds writes 288 lines a day per member, all summaries. Read a job's health from its summaries (`worst_ms` against `interval_s`), its slow passes from the two over lines (also counted as alarms), and what it did from its pass lines.

The passes are logs, not `/metrics` series: the worker metrics collector keeps one sample per worker and metric name, so per-job series would overwrite each other, and a sample per pass would add Valkey writes every 2 seconds per job. Only the two over lines are counted, as alarms. The audit ingest's last pass per member is also on `/metrics` (Command audit record, below).

## A seat's event loop, on request

`core.loop_sample` (`motet/core/commands/builtin/diagnostics.py`, `motet/core/workers/loop_sampler.py`) samples the event loop of the seat it is pinned to for `seconds` (0.5 to 30, default 10) and returns:

| Field | What it is |
|---|---|
| `busy_share` | The share of stacks of the loop thread, taken every 5 ms from a side thread, that were not waiting in the selector |
| `lag_ms` | `p50`, `p95`, `p99`, `max` and `n` of the delay before the loop ran a callback handed to it every 50 ms from that thread; a callback never run counts as the whole window |
| `top_sites` | The lines of Motet's own code the busy stacks were in, with their shares (`(no Motet frame)` for a busy stack with none) |
| `process_cpu_share`, `machine_cpu_share`, `cpus` | The process's CPU seconds per wall second, the machine's busy share over the window, and its processor count |
| `rss_mib`, `mem_total_mib`, `mem_available_mib` | The process's resident set and the machine's memory |
| `open_files`, `threads`, `loop_tasks` | The process's descriptors and threads, and the loop's tasks before and after |
| `connections` | Only with `connections`: the Valkey connections the process opened and closed in the window (`opened`, `closed`), the Motet code lines that opened or closed them (`opened_sites`, `closed_sites`: the first three lines of Motet's own code on the stack, innermost first) and the addresses opened to (`peers`) |
| `commands` | Only with `commands`: the Valkey round trips the process made in the window (`round_trips`; a pipeline or transaction is one), the commands in them (`commands`, and the most frequent `names`), the time spent waiting for their replies (`wait_ms`, from the end of a send to the last reply read for it), the same by the Motet code line that sent them (`sites`, sorted by wait, each with its most frequent command names) and by address (`peers`). A blocking read's wait is how long it blocked |
| `profile` | Only with `profile`: the CPU the process's Python threads used in the window, charged to the stacks they were in. Every 5 ms the side thread reads each thread's CPU from `/proc/self/task/<id>/schedstat` and charges the increase since its last read to the thread's stack at that moment, so a waiting thread costs nothing. Rows: `threads` (by thread name without numbers; the loop thread is `event loop`), `leaf` (innermost function), `packages` and `motet` (inclusive: a stack counts once for each package or Motet function on it) and `stacks` (the innermost 14 frames), each in CPU seconds; `cpu_s` is what was charged, `process_cpu_s` the process's CPU over the window (threads with no Python frame are the difference) and `sampler_cpu_s` the side thread's own. `available: false` off Linux |

The command's own wait yields the loop (`worker_sleep`), so the seat keeps running every other command while it is sampled; the sample holds one command slot. Connection and command tracking wrap redis-py's connection open and close, and its send and reply read, for the window only and restore them after; one window tracks each at a time. Pinned to the platform target (`worker.platform`), it samples a platform member. Only a platform process sends it, under the platform tenant or the seat's tenant: an entry the Valkey gateway stamped is refused, and through the HTTP execute route only a platform admin runs it. The scale bench's capacity test sends it to every worker seat of the tenant it loads.

## Tracing

A lightweight tracer records command/turn traces to JSONL files or Redis:

- `MOTET_TRACE_ENABLED` (default `false`)
- `MOTET_TRACE_BACKEND` — `file` (default, `MOTET_TRACE_DIR`) or `redis` (`MOTET_TRACE_REDIS_URL`, prefix `motet:trace:`)
- Retention: a trace older than `MOTET_TRACE_RETENTION_HOURS` (default 24) is removed, and beyond `MOTET_TRACE_MAX_TRACES` (default 5000) the oldest go first. A write starts a background prune (`trace_store.prune_traces` on a daemon thread) at most once a minute per process, never two at once, so no request waits on the filesystem.

OpenTelemetry export is not wired.

## Command audit record

A durable, access-controlled history of what ran (`motet/core/audit/`),
separate from transport. One Postgres row per command in
`audit.command_events`, keyed by (`created_at`, `tenant_id`,
`command_id`) so an event can only touch rows of the tenant whose stream
it came from: command id and type, task, conversation, parent
and root command, tenant and principal, the worker that ran it, agent and
model, what it acted on by name (`tool_name`, `workflow_id`, and the agent
loop round, `loop_iteration`), `created_at` (the envelope's, the partition key; set when the command is
made and kept by every rebuild of it, so every slice of a resumable command and every redelivery reports
to the one row; a schedule's fire is a command made when it fires), dispatched /
started / finished times, duration, status (`dispatched`, `started`,
`suspended`, `completed`, `failed`, `cancelled`), resume epoch, error
class, the user grant it ran under (`grant_jti`, never the grant), and which
sides reported (`recorded_by`). Payloads, results,
prompts, tool arguments and credentials are never recorded.

- **Write path.** `kick_process_command` appends a `dispatched` event
  after a successful enqueue; the executing worker appends `started` and
  a final event whose status follows the outcome. Events go to
  `{tid}:audit:events` (tenantless commands to `platform:`), capped at
  `MOTET_AUDIT_STREAM_MAXLEN` (default 50,000, approximate). Emission is on
  by default (`MOTET_AUDIT_ENABLED=false` turns it off) and never fails a
  command. Workers and seats only append; they hold no database URL.
  Any row whose tenant's Valkey answers `ASLEEP` (asleep or going to
  sleep, written by code that is no work of that tenant, so it never wakes
  it) goes to `platform:audit:events:tenants` instead
  (`events.tenant_actions_stream_key`): every emitter in
  `motet/core/audit/events.py`, so an admin's access row, an approval's
  row, the idle sweep's end of a lapsed keep-awake, the people sweep's
  invited roles and the command recorder's events alike. A strict row is
  written there as strictly, so the action it records goes ahead (an
  operator admin's read of a sleeping tenant's content is recorded, not
  refused); any other failure of the tenant's write still fails a strict
  row.
  Only platform code writes that stream; each entry names its own tenant,
  and the ingest reads it for the platform alone (`ingest.TENANT_ACTIONS`)
  and writes each row to the tenant it names, as it does the seat usage
  stream. The approvals expiry (`imf.approvals.expire`) leaves a sleeping
  tenant's requests for the first pass after its wake (`awake_only`,
  counted as `waiting_asleep`), and a decision refuses an approval past a
  request's end (`expires_at`) whatever the pass has done.
- **Ingest.** `imf.audit.ingest` on the platform worker (every 2 s) reads
  each tenant's stream in the `audit-ingest` group. A pass first reads
  every tenant's stream lengths in one pipelined round trip for each
  Valkey (`XLEN`; an entry is deleted once written, so the length is what
  is not yet written, pending entries included) and visits only the
  tenants with a non-empty stream; an idle pass opens no Postgres
  connection. More than 8 Valkeys are asked side by side, up to 8 at a
  time (`LENGTH_CHECK_SERIAL`, `DRAIN_WORKERS`). A Valkey that does not
  answer fails its own tenants' part of the pass (`lengths:<tenant>` in the
  pass's `failed`, `ingest_tenant_valkey_unreadable`); the others are
  asked one by one and drained. A visit (`drain_streams`) is two Valkey round trips for the
  tenant, whatever the number of its busy streams: one reads each busy
  stream's group row, takes over stale entries and reads the pending and
  the new entries; then each stream's batch is written in a transaction of
  its own; then one acknowledges and deletes the written entries and reads
  each stream's oldest remaining entry. A stream's first visit makes its
  group in a round trip of its own, and a stream that returned a full
  batch (500 entries) is read again, up to 5,000 entries a visit. A stream
  whose read, write or acknowledge failed keeps its entries pending and is
  reported; the tenant's other streams are written and acknowledged all
  the same. Tenants are visited side by side, up to 8 at a time
  (`DRAIN_WORKERS`), each worker on a Postgres connection of its own opened
  for the pass (a pass with one busy tenant uses one); a tenant whose
  Valkey does not answer or whose rows are refused fails alone. Each
  worker is the same sweep as its pass and wakes no tenant Valkey. A
  month's partition is asked for once in a process and remembered; a
  refused write, or a partition the retention pass dropped, makes the next
  write ask again. A member skips a
  tick while its previous pass runs (`scheduled_pass`), and the tenant
  list (the platform and every tenant with a Valkey of its own) is cached
  for 30 s; a tenant deleted since makes the pass read the list again
  rather than fail every tenant's streams. The rebuilds of what Valkey lost
  (`after_tenant`) run at most every 30 s across members
  (`motet:audit:ingest:housekeeping`), after the pass's visits, one tenant
  after another. After a tenant's rows are written
  its visit publishes `records_changed` on `{tid}:records:changed`
  (`motet/core/records/changed.py`: `runs` with the task ids, `actions`,
  `approvals`, `checks`, `cost`, `seat_usage`), never on the tenant's
  event channel, which every worker subscribes to. A stream that still
  holds an entry older than 30 s after its visit raises `ingest_lagging`
  (its age is in its id, read in the visit's last round trip), at most
  once a minute per stream, and a
  repeated drain failure is logged at most once a minute. Each member's
  last pass is kept in `motet:audit:ingest:passes` and exported on
  `/metrics` (`motet_audit_ingest_pass_ms`,
  `motet_audit_ingest_last_pass_age_seconds`). A visit that reads nothing
  from a non-empty stream whose group holds nothing pending deletes the
  entries the group already acknowledged (an `XDEL` lost after its
  `XACK`). The tenants are the
  platform, every tenant the catalog record knows (disabled ones
  included) and every tenant in the tenant index (a compute domain with
  no catalog row); the index alone when the record cannot be read. Each
  tenant's streams are read under its own keys; no run scans every
  tenant's keys. It drops an event whose
  tenant does not match its stream, upserts the batch in one transaction
  (earliest dispatch and start win, latest finish wins, status only moves
  forward, resume epoch only grows; a child's root is filled from its
  parent), then acknowledges and deletes the entries. A batch the database
  refuses stays pending and is read first on the next run. Each visit
  takes over (`XAUTOCLAIM`, 500 a round) entries another consumer has left
  unacknowledged for two minutes, a platform member that died mid-batch,
  and reads them with its own; every write is idempotent, so a batch taken
  from a run that was only slow, or written and not acknowledged, is
  written twice harmlessly. Only the
  platform worker has `MOTET_AUDIT_DATABASE_URL` (the `motet_audit_ingester`
  login); without it the run is a no-op. A new month's partition is added
  through `audit.ensure_month_partition` (SECURITY DEFINER), so the ingest
  login need not own the table. The same pass drains each tenant's cost
  stream into `audit.model_usage` (see [cost.md](./cost.md)), and its
  change stream into `records.kv` (see [memory-artifacts.md](./memory-artifacts.md)).
- **Reads.** `GET /api/v1/audit`, newest first with an opaque keyset
  cursor, filterable by principal, command type, status, conversation,
  task and time. A user sees their own commands, a `tenant-admin` their
  tenant, a platform admin any tenant or all (a read beyond their own
  tenant is itself recorded, `api.audit_read` under `platform`). A
  platform admin's successful write in another tenant is a row in that
  tenant (`api.platform_action`, the admin as principal, `METHOD /route` as
  the task; `motet/interfaces/api/shared/platform_actions.py`), so the
  tenant admin sees every change the platform made; Manage tags it
  "platform". The API
  reads with `MOTET_AUDIT_READ_DATABASE_URL` (the `motet_audit_api`
  login, NOINHERIT): each query runs under `motet_audit_reader` with
  `motet.tenant_id` set, or `motet_audit_admin`, so row-level security
  enforces the scope. 503 when the API has no read URL. Each row carries
  `may_have_log_lines` (`command_may_have_lines` in
  `motet/core/observability/seat_logs.py`): true for a failed command (its
  failure line), a `core.tool_execution` (a workspace command's output) and
  a bundle's own command; false for model calls and other core commands,
  which write no seat log lines under their id. Manage offers a row's logs
  link only when it is true.
- **Principal names.** The records hold principal ids. The API keeps a
  per-tenant directory, `catalog.principals`
  (`motet/core/security/principal_directory.py`): when it authenticates a
  request (`authenticate_connection`, behind both principal dependencies) it writes the principal's display name
  and email from the identity provider, the roles the request carried
  (after scoping) and its kind (`person`, `service_account`, `api_key`,
  `header`), off the request, at most every 5 minutes per principal per
  process and at once when any of them changes (an empty name or email
  never erases a known one). `GET /api/v1/audit` and the cost
  API's `summary/by_principal` and `events` return `principals`, the name
  and email of each id on the page (on the audit list also the person an
  access row read, its `subject_id`; access rows are [privacy.md](./privacy.md)), read from the directory of the tenants
  read (every tenant for a platform admin's all-tenants read). `GET
  /api/v1/audit/principals?q=` finds people by name, email or id in the
  same scope (a user gets only themselves). An id the API has not
  authenticated since the directory began stays unresolved; a directory
  that cannot be read leaves the page's ids unresolved, not the page
  failed. A tenant delete deletes its rows. `GET /api/v1/people` (the
  organization's admin; a platform admin for the organization it names)
  lists the tenant's `person` rows by name, at most 1000, with their roles
  (less Keycloak's `offline_access`, `uma_authorization` and
  `default-roles-*`, which every user holds), first and last seen, and
  their open `approver` and `reviewer` grants; a grant holder with no row
  is listed as never signed in, and a directory that cannot be read is a
  503. It is Manage's Organization › People, read only: someone added in
  the identity provider appears after their first sign-in, and a role
  change at their next request.
- **Manage Audit.** Filters by time window (last hour, 24 hours, 7 days,
  30 days, any time, or a custom range), by person (picked by name or
  email from the directory), command type, status, conversation and task.
  People show by name, with email and id on hover. Times are the viewer's
  local time, and the column names the zone. A row's task link opens the
  task flow for a tenant or platform admin; for anyone else it narrows the
  Audit to that task's commands. A memory admin action shows as a "memory" row naming
  the person and the admin's reason (`detail`), linking to that person on
  Manage › Memory instead of a task. `?taskId=` and `?commandType=` open
  the page filtered over any time (Memory's "Open the record" links use
  both).
- **Logins.** The migrator creates or updates `motet_audit_ingester`,
  `motet_audit_api` and `motet_audit_retainer` from
  `MOTET_AUDIT_INGEST_DB_PASSWORD`, `MOTET_AUDIT_API_DB_PASSWORD` and
  `MOTET_AUDIT_RETENTION_DB_PASSWORD`.
- **Schema.** Alembic, `python -m motet.core.audit.migrate` (the migrator
  runs it, then provisions the logins; version
  table `motet_alembic_version`). Monthly range partitions on `created_at`; the
  ingest creates a missing month's partition. Row-level security with
  NOLOGIN roles: `motet_audit_ingest`, `motet_audit_reader` (rows of the
  tenant in `motet.tenant_id`), `motet_audit_admin` (all tenants),
  `motet_audit_retention`.
- **Retention.** `imf.audit.retention` (platform worker, every 6 hours,
  the `motet_audit_retainer` login at `MOTET_AUDIT_RETENTION_DATABASE_URL`)
  makes sure this month's and the next two months' partitions exist,
  deletes each tenant's rows older than its retention in batches, and
  drops whole partitions past the operator maximum
  (`audit.drop_partitions_before`, SECURITY DEFINER). A tenant's
  retention is `audit_retention_days` on its domain record, or the
  platform default `MOTET_AUDIT_RETENTION_DAYS` (365), held between 30
  days and `MOTET_AUDIT_RETENTION_MAX_DAYS` (730). The organization's
  admin sets it (`PUT /api/v1/tenants/{id}/audit-retention`, `motet
  tenants audit-retention`, Manage › Privacy's Retention view; 0 for the
  platform default; outside the bounds is a 400), its Audit row
  (`api.audit_retention_set`, old and new days) written first; the
  operator sets it at provisioning (`--audit-retention-days`), and a
  provision that does not name it keeps it. A shorter period deletes
  older rows at the next pass.
- **Redaction.** Deleting a person's data in a project
  ([privacy.md](./privacy.md)) replaces their id on that project's rows
  written so far with `redacted-` and 32 hex characters of a SHA-256 over
  the tenant and the id (`redacted_principal_id`): the same for that
  person across the tenant's projects, so their rows still group and
  anyone who knows the id finds them; the id cannot be read back from it.
  `redact_principal` appends one event (`kind: redact_principal`) to the
  tenant's audit stream and to the platform's stream for tenants' rows
  (only that one while the tenant's Valkey sleeps); the ingest applies
  each where it stands in its stream, so a row still waiting there before
  it is redacted too. It sets `principal_id` and `subject_id` where they
  are the person, and an `item_ref` of `person:<id>`, on the tenant's rows
  in that project with `created_at` at or before it; the upsert keeps a
  stored id, so a later event for a redacted command does not bring it
  back. Rows stay for their retention. Cost rows (`audit.model_usage`),
  the principal directory and rows with no project or another project
  keep the id. Every tenant the
  catalog record knows is read from its stored domain record
  (`retention.tenant_retention_days`), a tenant whose Valkey sleeps
  included: no tenant Valkey is read or woken. A tenant whose record
  cannot be read has nothing deleted that pass (the report's `unknown`);
  its rows wait for the next pass or the partition drop.
  The same pass keeps partitions ahead for `audit.model_usage` and drops
  its partitions past `MOTET_COST_RETENTION_DAYS` (400).

## Task flow and events

- **Task flow, from the audit record, on every stack.** `GET /api/v1/audit/tasks` folds the record into one row per task in a window (24 hours by default): its root command's type and status, its command and failure counts, who it ran for; API actions (`api.*`) are not counted, and a task only the API recorded (every row's `recorded_by` is `{api}`: a setting changed or an approver assigned, under a target such as `approvers:acme`) is not a task. `root_command_type` keeps the tasks one command type started (a `HAVING` on the root's type, so the counts still cover every command of a kept task); Manage's Tasks offers it as "Started by" and the CLI as `audit tasks --started-by`. `GET /api/v1/audit/tasks/{task_id}` returns its commands oldest first (up to 2,000), the graph of which dispatched which and a summary (`motet/core/audit/task_flow.py`). Both hold the audit record's scopes and record a platform admin's cross-tenant read. Each row names what its command acted on, as metadata: `tool_name`, `workflow_id` and `loop_iteration` (audit migration `0028`; the worker notes them once the command is built, `command_subject`, and sends them with the final event). The agent loop stamps its round (`agentic_loop_iteration`) on the metadata of the model call and of the tool and workflow commands that round dispatches, so each of their rows names it. A model call (`core.model_inference`, `core.model_stream`, `core.image_generation`; `MODEL_COMMAND_TYPES`) names the provider and model it resolved: the command calls `note_model` once it has resolved them and again once the adapter is chosen, the slice's recorder is `active` while the body runs, and the final event carries them, so a call the provider refused still names its model. Its dispatch and start events leave the model blank rather than send the model settings its envelope inherited from the turn; other commands keep those inherited settings. Manage's Tasks and Task Flow read them, for tenant admins and platform admins; `motet-cli audit tasks` and `audit task`. The platform admin tools read the same record on the platform worker through `core.admin_read`: `motet_admin.get_task_history` and `motet_admin.search_tasks` (the caller's tenant's tasks in a window, by status, starting command type or a task id fragment), `motet_admin.get_task_detail` (summary and commands) and `motet_admin.get_task_flow` (the same plus the graph), and the recent commands in `motet_admin.get_worker_detail` (every tenant). They read with the platform worker's ingest login (`MOTET_AUDIT_DATABASE_URL`, `switch_role=False`), whose role sees every tenant, so the query's tenant filter is their scope; they return metadata only, never a command's data, result or events. Manage colors nodes by command family (turn, analysis, model, tool, …). Live status is a chip plus border: blue dashed in flight (dispatched or started) vs purple dashed suspended, same `command_id` node, not a node per Taskiq slice; a resumable command shows its resume epoch. Workers **Active** stays slot occupancy; a suspended parent holds zero.
- **Show inputs and result.** `GET /api/v1/audit/commands/{command_id}/content` (Manage's Task Flow, `motet-cli audit content`) returns one command's data and result through the access check (item kind `command`, owner and project from the audit record or `cmd:meta`): the person it ran for reads it; an admin reads another person's inside an open case covering them, or with a `reason`, the access row (`api.command_content_read`) written first; under `off` nobody else. It reads the command's working state (`cmd:data`, two times its timeout and at least five minutes; the result from `cmd:outcome`, kept as long) while it lasts, else the activity record's entry for it (`motet/core/activity/content.py`); `source` says which, or `none`.
- **The activity record.** `audit.activity_entries` (audit migration `0030`; `motet/core/activity/`): one entry per command recorded at the `diagnostics` level, or per tool call and turn at the `actions` level (the action record, below), in the public and sealed type (`motet/core/privacy/sealed_record.py`): in clear the ids, command type and tool, status and error class, duration, the grant that recorded it and when it expires; sealed under the tenant's key (context `activity_record`, bound to the entry's key, tenant, project and principal) the command's data and outcome, at most 256 KiB. While a case's diagnostics part covers a command's scope ([privacy.md](./privacy.md), Cases), the audit recorder appends its entry when it finishes to `{tenant}:activity:entries` (append only through the Valkey gateway; a failure is logged, never raised into the command); the scope is read from `{tenant}:tenant:diagnostics` with a 15-second cache in each process. The audit ingest drains the stream like the others (`ACTIVITY`): an entry is inserted once; a tombstone (a cleared conversation, a person's deleted data) deletes the entries written before it, in order. Entries expire 7 days after the part that recorded them ends (`imf.audit.retention`); a tenant delete removes them. Readers go through the check (Show inputs and result).
- **The action record.** The activity record's `actions` level (`motet/core/oversight/action_record.py`, `record_action` in `motet/core/activity/record.py`): off until a tenant admin turns it on for the organization, a project, an agent, or an agent in one project (`catalog.action_record_scopes`, audit migration `0034`; retention 7 to 365 days, 90 by default; Audit rows `action_record.scope_added` / `action_record.scope_removed` first). Each change moves the tenant's `oversight` revision and projects the scopes with the organization's `admin_data_access` to `{tenant}:policy:oversight` (read-only for seats; `imf.catalog.project` rebuilds it; changing the setting re-projects). When a `core.tool_execution` or a turn (`core.agent_turn`, `core.resume_agent_turn`) finishes where a scope covers its project and agent (the longest retention wins; a call counts as its oversight agent's, the agent whose turn it is part of, so a sub-agent's is its parent turn's and a call no agent's turn started has none; [tools.md](./tools.md), Which agent's settings apply), the recorder appends one entry: in clear the tool, the system it reached (`target`: `mcp.<server>`, a bundle id, `core`), the agent, the outcome and timing, and the approval it ran under (`approval_id`, noted by `core.tool_execution`'s policy check), with the person, conversation, task and command ids; sealed a call's arguments and result, a turn's last user message and its reply. A call through `core.tool_call` is recorded as its target's own call. Under `off` the entry has no sealed part. Entries expire after their retention and go with their conversation, the person's data or the tenant, like diagnostics entries. `/api/v1/action-record` (Manage › Agent actions, `motet-cli action-record`) lists entries as metadata (an admin's are the organization's, a reviewer's those in their grants, a member's their own) and opens one through the check (item kind `action`): the person; a reviewer (a `reviewer` grant per project or agent, only under `with_reason`; basis `review`); an admin in a case or with a reason. Every read but the person's writes an `api.action_view` access row first. The members' notice says the record is on and whether reviewers read it ([privacy.md](./privacy.md)).
- **Machine check outcomes.** `audit.check_outcomes` (audit migration `0035`): one row per hit of the organization's machine checks ([tools.md](./tools.md), Machine checks), metadata only: the check, verdict (`flag`, `block`), the categories found, where (`tool_arguments`, `tool_result`, `reply`), the tool, and the person, agent, conversation, task and command ids. Seats append to `{tenant}:checks:outcomes`; the audit ingest drains it (`CHECKS`); rows are kept 90 days (`imf.audit.retention`) and go with the tenant. Each hit also publishes `core.check_flagged`. `GET /api/v1/checks/flags` lists them by standing, like action record entries.
- **Stack kind and debug mode.** `MOTET_STACK_KIND` is `developer` or `production` (unset or unknown is `production`). `debug_mode()` (`motet/core/utils/env.py`) is `MOTET_DEBUG_MODE` on a developer stack and false on a production one, and every reader of debug mode asks it. `MOTET_LOG_CONTENT` is developer-only too: with it on and the level at DEBUG, log lines carry a person's content ([privacy.md](./privacy.md), Logs); a production process with `MOTET_DEBUG_MODE`, `MOTET_MCP_REMOTE_ALLOW_PRIVATE` or `MOTET_LOG_CONTENT` on refuses to start. Debug mode changes nothing about what is recorded or kept (recording more is a case's diagnostics part); it only serves `/api/v1/debug`; `enforce_stack_policy` refuses an API or worker process on a production stack with `MOTET_DEBUG_MODE` on. A seat takes `stack_kind` and `debug_mode` from its platform at every wake (`seat_config`; a golden is cut without them). Local Compose and the test session are developer stacks; the deployer's template takes both values from the env file, production and off by default.
- `/api/v1/debug` — a developer stack in debug mode, platform admins only: `commands/{command_id}` (one command's metadata, decrypted data and result), routing statistics and traces. A command read covers one tenant (Manage's selected one, else the caller's own; another tenant's command is 404); reading a tenant other than the caller's writes an Audit row `api.debug_read` under that tenant first (strict: no row, no read, 503), so that organization's Audit page shows it.
- `/api/v1/events` — real-time SSE stream of the caller tenant's EventBus events (Redis pub/sub), filterable by event kind. After the fail-closed tenant check, `event_visible_to` decides who gets an event: the person and project it names, read from its `data` or else the publisher's `provenance` (`publish_event` stamps both there), go to that person in that project; a project's event with no person to that project's members; an event that names neither (the organization's own: webhooks, registry notices) to tenant admins only. The agent loop's `reasoning_step` on the bus carries its metadata only (`reasoning_events.BUS_FIELDS`: ids, step, action); its goal, thought and observation reach the person on their own task stream. Every stream in an API process shares one Valkey pub/sub connection, the process's event hub (`motet/interfaces/api/shared/event_hub.py`): it subscribes a channel on its first client and unsubscribes after its last, drops a client whose queue of 1,000 fills (its stream ends; the client reconnects), and after losing Valkey subscribes again and gives every client a resync. A stream sends a `: connected` comment once the hub has subscribed its channels (it waits at most 2 s) (a proxy that holds headers until the body starts passes them at once, so a client knows it is connected) and a `: keepalive` comment every 20 s while quiet.
- **An organization's health, in its admin's terms.** `GET /api/v1/health` (`motet/interfaces/api/v1/health.py`, from `motet/core/audit/health.py` and the approvals record; the organization's admin, or a platform admin naming one, whose read is recorded as `api.health_read`; outside a project) gives, for a window (24 hours by default): each agent's turns, failures and median reply (a turn's first event to its last finish, completed turns only); the organization's runs and why the failed ones failed; how often an agent could not start; approval requests waiting; and what needs the admin now (`attention`: people who must reconnect a service, by service; an MCP server that cannot be reached or needs sign-in; a bundle that failed to start). A run is a task started by people's work: an agent turn or its resume, a workflow, a direct tool call, an event handler, file indexing or a bundle's command, read from rows the executing side recorded; seat wakes, releases, memory upkeep and reads are plumbing, not runs, and a failed seat wake counts as an agent that could not start. A failed run's cause is what finished failed first in it (`agents`: a turn, a model call or a seat wake; `tools`: a tool, MCP or bundle; `files`: reading or indexing a file; `handlers`; `other`), not its `error_class`, which is mostly a generic `Error` or an exception name. `/health/agents` gives each agent over 7 days (Manage's Agents), `/health/connections` who must reconnect what. Seats, hosts, workers and workspaces never appear; the operator's machine views stay in Infrastructure. Approval requests waiting counts pending requests not yet past their end (`count_pending`). Manage's Home reads it once a minute and takes its waiting count from the pending approvals list, which refetches when approvals change; `motet-cli health`.
- **`records.changed`: open pages refresh when their record does.** `records_changed(tenant, records, task_ids)` (`motet/core/records/changed.py`) publishes one small message on `{tenant}:records:changed`, never on the event channel, naming the records that changed (`runs` with up to 50 task ids, `actions`, `approvals`, `checks`, `cost`, `seat_usage`, `schedules`, `policy`, `budget`) and never what changed. Every writer of a record a page watches calls it after its write commits: the ingest after a tenant's rows are written; the approvals record on a decision, an expiry and a person's own approval (after the resumed turn's task is recorded); the schedules record on create, update, status change and delete (so a fire's last run too); and the API routes that write tool rules, approvers, provider tools, check settings, the action record's scopes and reviewers (`policy`) and the budget (`budget`), through the `publishes(record)` route dependency, which publishes only when the route returns without raising. A stream whose `event_kinds` names `records.changed` receives these as events of that kind (`data.records`, `data.task_ids`, `data.tenant_id`) and one with `data.resync` after the hub reconnected; asking only for `records.changed` subscribes nothing else. `tenant_id` picks the organization for them (`require_tenant_access`: a platform admin any, anyone else only their own); other events stay the caller's own. Manage and Chat Explorer open one such stream per tab (`RecordsFeedProvider` in `@motet/ui-common`); a page refetches its own record through its own API when a change names it, at most every 2 s and not while the tab is hidden, and once on every reconnect or resync; its poll drops to one minute while the stream is up. A lost message makes a page late by up to that minute, never wrong. A tenant whose Valkey sleeps answers the publish `ASLEEP` (no page listens on its channel then); that is logged at info, any other publish failure as a warning.
- **EventBus channels.** `EventBus.publish` (`motet/core/workers/events.py`) picks the channel from the event's `tenant_id` (in `data`, or the event itself when it has no `data`): `{tenant}:events:channel`, or `motet:events:channel` when it names no usable tenant. A process that serves one tenant (a seat) publishes every event on its home channel whatever the event names, and a blank seat publishes none.
- **Command events publish as the command's tenant.** `motet.publish_event` / `motet.events.publish`, the path command and bundle code use, apply `motet_sdk.events.event_for_tenant` with `motet.tenant_id` before the bus: an event that names no tenant gets the command's (written into `data`), and one that names another tenant raises `PermissionError` and is not published, on the platform worker as on a seat. A command with no tenant publishes on the platform channel and may not name one. Bundle code publishes only `{bundle}.*` kinds (`namespaced_kind`), and every event leaves stamped with an `event_id` and `provenance` (`publisher`, `command_id`, `principal_id`, `tenant_id`, `depth`; `stamp_provenance`), whatever the publisher set. A hosted bundle's remote context, the bundle process servicer (`bundle_process_event_refused`), `MockMotetContext` and `LocalRuntime` apply the same functions. Runtime code that publishes on a given tenant's channel (vault and OAuth changes, MCP lifecycle, bundle registry notices, command lifecycle) calls the bus directly; the bus gives an event without them a fresh `event_id` and `provenance` `{publisher: core}`.
- **Command lifecycle events carry no results.** Every command publishes `{command_type}_started`, `_completed` and `_failed` (`_lifecycle_event` in `motet/core/workers/command_tasks.py`): `command_id`, `command_type`, `status`, the worker, task, conversation, tenant, principal and motet, timing (`started_at`, `completed_at`, `execution_time_ms`), `tool_name` for a tool execution and a failure's `error.type`; never the result or the error's message, with `publisher: core` provenance. `_completed` is published after the outcome is stored (`cmd:outcome`), so a consumer that reads the result from there never races the write. `GET /api/v1/events?unpack_result=true` does that read for the caller, only for events that name the caller's principal, from the caller's tenant keyspace (`completed_command_result`), and sets `data.result` and merges `result.data` into `data`. Observing needs `events: observe` and is scoped for bundle code ([bundles.md](./bundles.md)).
- **The core catalog.** Besides lifecycle events the platform publishes `core.conversation_created` (a conversation's first registration, `register_or_touch_conversation_sync`: ids, agent and surface, never the title, which is the person's words and sealed in the registry), `core.artifact_created` (each artifact store put, Redis and S3: ids, kind, content type, size, the storing bundle, never the content) `core.bundle_installed` (each install row `install_package` writes: bundle, version, publisher, `install` | `upgrade` | `reinstall`), and `core.approval_requested` / `core.approval_decided` (a call waiting for approval and its decision: ids, tool names, status, who decided; never the arguments or the note; `announce` in `motet/core/oversight/approvals.py`), through `publish_core_event` in `motet/core/workers/core_events.py` with `publisher: core` provenance naming the running command when there is one; a failure to publish is logged, never raised. The models are `motet_sdk.event_catalog` (`CATALOG_VERSION`, `EventBatch[T]`, `model_for_kind`, `is_triggerable`: a core catalog event or a bundle's event in its own namespace; everything else is live only). A bundle cannot publish a kind ending in `_started`, `_completed` or `_failed`.
- Health: `/health` on the API; MCP servers' state is `GET /api/v1/mcp/servers` (see [mcp.md](./mcp.md#control-and-status)).

## Paths

- Package: `motet/core/observability/` (`logging.py`, `metrics.py`, `distributed_metrics.py`, `tracing.py`, `trace_store.py`)
- Seat logs: the host agent's `seat_logs.py` (host collector and live tail), `egress_log.py` (egress refusals) and `identity_server.py` (`POST /log`), `motet/core/seat/tenant_log.py` (guest emitter and masking), `motet/core/observability/seat_logs.py` (reads, retention), `motet/interfaces/api/v1/logs.py`, `motet-sdk/src/motet_sdk/cli/logs.py`, Manage `pages/LogsPage.tsx`
- APIs: `motet/interfaces/api/v1/debug.py`, `events.py`, `audit.py`; `/metrics` in `motet/interfaces/http.py`
- Principal directory: `motet/core/security/principal_directory.py`, `motet/interfaces/api/shared/principals.py`; schema `motet/core/audit/migrations/versions/0018_catalog_principals.py` and `0039_principal_roles.py`; People `motet/interfaces/api/v1/people.py`
- Onboarding: `docs/developer_onboarding/observability-debugging.md`
