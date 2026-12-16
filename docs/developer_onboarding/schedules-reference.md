# Schedules reference

Every keyword, status, limit, route and command for schedules. It does not teach scheduling: [Run work on a schedule](./scheduled-commands.md) does. Samples that call `motet.schedules` are bundle code and run inside a `@motet.command`.

## Kinds of schedule

| `schedule_type` | Runs | Timing keywords |
|---|---|---|
| `immediate` | Once, now | None |
| `delayed` | Once, at a time | `scheduled_at` or `delay_seconds`, not both |
| `recurring` | Repeatedly, until it is cancelled or reaches a limit | `cron_expression` (with `timezone`) or `interval_seconds` |

`conditional` is refused when the schedule is created.

## `motet.schedules`

| Call | What it does |
|---|---|
| `motet.schedules.create(target, data, schedule_type, **keywords)` | Creates a schedule and returns a dict with its `schedule_id`. A failure raises `CommandExecutionError` (`from motet_sdk import CommandExecutionError`) and creates nothing |
| `motet.schedules.list(run_as=None, status=None)` | The schedules the bundle created; `status="active"` or `"paused"` filters |
| `motet.schedules.get(schedule_id, run_as=None)` | One of them, or `None` unless this bundle created it |
| `motet.schedules.suspend(schedule_id)` | Pauses it |
| `motet.schedules.resume(schedule_id)` | Starts a paused schedule again, or one that ended `failed` |
| `motet.schedules.cancel(schedule_id)` | It never fires again; the record stays, with status `cancelled` |
| `motet.schedules.delete(schedule_id)` | Removes the schedule and its record |

Each method takes `run_as=` for schedules the bundle created as one of its service principals. A bundle sees and changes only the schedules its own code created; a change to any other, or one its status does not allow, raises. Changing a schedule needs `schedules: manage` in the bundle's permissions; listing and getting its own schedules needs nothing.

A schedule's attributes cannot be changed once it exists. To change its timing or limits, delete it and create it again.

### Keywords of `create`

The first three arguments are positional: the target command's registered name, its data as a dict, and the kind of schedule. The rest are keywords, and a keyword not in this table is a `TypeError`.

| Keyword | Meaning |
|---|---|
| `name` | A name to find the schedule by |
| `scheduled_at` | When a `delayed` schedule runs: a datetime or an ISO 8601 string |
| `delay_seconds` | The same, as seconds from now |
| `cron_expression` | When a `recurring` schedule runs: five fields, read to the minute |
| `timezone` | The IANA time zone a `cron_expression` is read in (`"America/New_York"`: 09:00 there, across daylight saving); UTC when omitted |
| `interval_seconds` | A `recurring` schedule's fixed gap, at least 60 |
| `max_executions` | Stop after this many runs, at least 1. The run that reaches it marks the schedule `completed` |
| `recurring_until` | Stop after this time: a datetime or an ISO 8601 string, and a time without an offset is UTC. It must be in the future |
| `timeout_seconds` | The longest one run may take (300 through the API when omitted) |
| `priority` | 1 is highest and 10 lowest (5 through the API when omitted) |
| `max_retries` | Retries of one run after a failure (3 through the API when omitted) |
| `schedule_context` | Model, agent and surface for each run (`agent_id`, `surface_id`, `model_provider`, `model_name`, `model_profile_name`, `enable_thinking`, `reasoning_effort`). Roles and Motet's other turn settings in it are dropped |
| `run_as` | One of the bundle's own service principals: see [Running a schedule as a service principal](./sdk-permissions-and-credentials.md#running-a-schedule-as-a-service-principal). Without it a run is the schedule owner's |

When both `max_executions` and `recurring_until` are set, the schedule stops at whichever comes first.

## What a schedule can run

- **A core command any member of an organization may run**: an agent turn (`core.agent_turn`; a bare `agent_turn` means the same), a tool (`core.tool_execution`), a workflow (`core.workflow_execution`), a model call, memory and conversation commands. `GET /api/v1/schedules/command-types` lists them.
- **A bundle command installed for your organization**, `<bundle>.<command>`. Its data is checked against that command's schema when the schedule is created. A bundle or command your organization does not have is refused with an error naming it.
- **From bundle code**: the bundle's own commands, a `depends_on` bundle's, and the core commands its manifest's `permissions` allow among those above.

The platform's own commands (seats, schedules, deployment) and the steps the runtime runs for itself (`core.gather`, `core.resume_agent_turn`, `core.memory_summarize`) are refused as a target with "cannot be scheduled", whoever asks.

Where a run executes is decided by its target command, never by the schedule: a core command runs on the organization's workers, a bundle's command where that bundle runs. `motet.schedules.create` has no worker-targeting keyword.

## Who a run is

A stored schedule holds no user grant. Each fire is given its own for the schedule's owner, or runs as the `run_as` service principal with no user.

A run carries the roles its owner holds when it fires, read from the identity provider each time. Nothing about roles is stored with a schedule, so a role taken away stops applying at the next run. While the identity provider cannot be read, a run waits and is tried again a minute later.

When an agent in a chat calls `core.schedule_command`, the turn waits for the person to approve the schedule in Chat Explorer before it exists. Where nobody can be asked (inside a scheduled run, the OpenAI-compatible API, a client that runs its own tools) the call is refused. An admin turns the ask off with a tool-policy rule that allows the tool by name:

```bash
motet tool-policy add core.schedule_command allow
```

Schedules a bundle makes with `motet.schedules`, and a person's own through Automations, the API or the CLI, are not held for approval.

## Cron expressions

A cron expression has exactly five fields. A sixth (seconds) field is refused.

| Field | Values |
|---|---|
| Minute | 0 to 59 |
| Hour | 0 to 23 |
| Day of month | 1 to 31 |
| Month | 1 to 12 |
| Day of week | 0 to 6, Sunday to Saturday, or `SUN` to `SAT` |

| Expression | Fires |
|---|---|
| `* * * * *` | Every minute |
| `*/15 * * * *` | Every 15 minutes |
| `0 * * * *` | Every hour |
| `0 0 * * *` | Every day at midnight |
| `0 9 * * MON-FRI` | Weekdays at 09:00 |
| `0 18 * * MON,FRI` | Monday and Friday at 18:00 |
| `0 12 1 * *` | The first day of each month at noon |

## Statuses

| `status` | Meaning |
|---|---|
| `active` | It will fire |
| `paused` | Suspended; resume starts it again |
| `completed` | A one-time run is done, or a run reached `max_executions` or `recurring_until` |
| `expired` | `recurring_until` passed between runs; set by an hourly cleanup |
| `cancelled` | Cancelled; it stays listed |
| `failed` | A recurring schedule's runs failed three times in a row, or a one-time schedule's run failed |

A run fails when its target command ends in an error (an agent turn that is refused, a tool that raises) or cannot be sent to a worker. A failed run adds one to `consecutive_failures` and stores the error in `last_error`. `execution_count` counts successful runs only, and a successful run sets `consecutive_failures` back to 0. The number of failures in a row that ends a schedule (`max_consecutive_failures`, 3) is reported on the schedule and cannot be set when one is created.

When a schedule ends `failed`, the organization's event bus gets `core.schedule_stopped` ([the event catalog](./sdk-events.md#the-event-catalog)), and the schedule's owner is mailed: one mail every 10 minutes at most, naming each schedule of theirs that stopped and linking to Automations, without the error. A schedule whose owner is a bundle's service principal, or a member with no address, mails the organization's admins. An owner an organization's own identity provider signs in is not mailed.

Resume starts a `failed` schedule again with `consecutive_failures` at 0: a recurring one at its next time, a one-time one right away. It counts toward the schedule caps again, so the resume is refused (409) at a cap. A schedule past `recurring_until` or `max_executions` is not resumed.

## Limits

| Limit | Value |
|---|---|
| How often a schedule fires | At most once a minute: `interval_seconds` of at least 60, a cron of five fields |
| Schedules a person may have that can still run (active or paused) | 50 |
| The same for an organization | 2,000 |
| Overlapping runs | None: a fire is skipped while the schedule's last run is still running |

A bundle's declared schedules (`schedules/*.yaml`) are not counted toward a cap; schedules it makes with `motet.schedules.create` are. A create past a cap raises `CommandExecutionError` (409 from the API). An organization's admin may lower either cap (`motet tenants schedule-limits`); raising one is Motet's, with the organization's plan.

## A declared schedule

An `app` bundle declares a schedule in `schedules/<name>.yaml`. Installing the bundle creates it for the organization, owned by the bundle; an upgrade updates it by name and an uninstall cancels it. Only recurring schedules can be declared: a one-time schedule belongs to code.

<!-- docs-validate: skip -->
```yaml
# schedules/weekly-pipeline-report.yaml
name: weekly-pipeline-report        # the file's own name
description: Monday summary of open deals
target: core.agent_turn             # a core command, or a command of a depends_on bundle
data:
  agent_id: sales.assistant
  messages: [{role: user, content: "Summarise last week's pipeline changes."}]
when:
  cron: "0 9 * * MON"               # or interval_seconds (at least 60)
  timezone: America/New_York        # optional; UTC when absent
  until: "2027-12-31"               # optional
  max_runs: 52                      # optional
run_as: sales/reporter              # one of the manifest's run_as entries
enabled: true                       # false installs it paused
```

| Checked by | What |
|---|---|
| `motet bundle lint` | Each file's shape |
| Publish | The cron expression; that `run_as` is one of the manifest's `run_as` entries; that the target is a core command, or one of a bundle in `depends_on`, that the bundle's `permissions` allow; that a core target's `data` fits it |

A declared schedule runs in the project the install names (`default` unless the organization's admin picks another), as its `run_as` principal or the bundle's namespace. The admin may pause one or change its timing, and both are kept across upgrades. The rest is the publisher's and changes only with a new version. In Manage this is **Schedules** on the installed package in the Packages tab. From a terminal:

```bash
motet deploy schedules sales-app                               # each one, its status and next run
motet deploy schedules sales-app --project prod
motet deploy schedules sales-app --cron "weekly-pipeline-report=0 8 * * MON" --timezone weekly-pipeline-report=Europe/Paris
motet deploy schedules sales-app --pause weekly-pipeline-report
motet deploy schedules sales-app --reset weekly-pipeline-report   # the package's own timing, running
```

Through the API it is `GET` and `PUT /api/v1/deploy/{id}/schedules`, with `project` and `overrides` by name (`cron` or `interval_seconds`, `timezone`, `paused`). A schedule whose target or data the organization cannot run is listed as `missing`, and the publish result's `declared_schedules` says why.

## API routes

All are under `/api/v1/schedules` and take a bearer token.

| Method and path | What it does |
|---|---|
| `GET /` | Lists schedules: a member sees their own, an organization's admin the organization's. Query: `status`, `schedule_type`, `limit` (50), `offset`, and `mine=true` for only your own, also as an admin |
| `GET /command-types` | The core commands a schedule may target |
| `GET /stats/summary` | Counts of the organization's schedules |
| `GET /{schedule_id}` | One schedule, as `{"schedule": {...}}` |
| `POST /` | Creates a schedule. 400 for a `recurring_until` in the past; 409 at a cap |
| `POST /{schedule_id}/suspend` | Pauses it |
| `POST /{schedule_id}/resume` | Resumes a paused or `failed` schedule. 409 when resuming a failed one would pass a cap |
| `DELETE /{schedule_id}` | Cancels it: the record stays with status `cancelled` |
| `DELETE /{schedule_id}/delete` | Removes the schedule and its record |

A schedule in a response carries `schedule_id`, `name`, `command_type`, `schedule_type`, `status`, `created_at`, `scheduled_at`, `next_execution_at`, `last_execution_at`, `execution_count`, `max_executions`, `recurring_until`, `consecutive_failures`, `max_consecutive_failures`, `last_error`, `created_by`, `conversation_id`, `summary` and `workflow_id`. `max_executions` and `recurring_until` are `null` when the schedule has no limit.

There is no list of a schedule's past runs on the schedule. Each run's target is a command like any other, so its row is on the command history (`GET /api/v1/audit`, filtered by `command_type`).

The body of `POST /` takes `command_type`, `command_data`, `schedule_type` and the keywords of `create` above under the same names, except `run_as`:

```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -X POST $MOTET_API_URL/api/v1/schedules/ \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Daily Report",
    "command_type": "core.agent_turn",
    "command_data": {"messages": [{"role": "user", "content": "Summary"}]},
    "schedule_type": "recurring",
    "cron_expression": "0 9 * * *",
    "max_executions": 30,
    "recurring_until": "2027-12-31T00:00:00Z"
  }'
```

### Worker targeting

`POST /` takes four routing fields beside the schedule itself. `motet.schedules.create` takes none of them.

| Field | What it does |
|---|---|
| `target_worker_id` | Every run goes to this worker. Platform role only |
| `preferred_worker_ids` | Runs prefer these workers, in order. Platform role only |
| `worker_affinity` | A key that keeps runs on the same worker while it serves the command |
| `avoid_worker_ids` | Runs never go to these workers |

An organization's schedule that names `target_worker_id` or `preferred_worker_ids` answers 403: its runs are routed within the organization's own workers.

## CLI commands

| Command | What it does |
|---|---|
| `motet schedules list` | What exists, its status, runs against its limit and end time. `--status`, `--schedule-type`, `--limit`, `--offset` |
| `motet schedules get <id>` | One schedule, with its failure count and last error |
| `motet schedules create` | `--command-type` and `--schedule-type` are required; `--command-data` (JSON), `--name`, `--cron`, `--interval-seconds`, `--scheduled-at`, `--max-executions`, `--until`, `--timeout-seconds`, `--priority`. A cron given here is read in UTC |
| `motet schedules suspend <id>` | Pauses it |
| `motet schedules resume <id>` | Resumes it |
| `motet schedules cancel <id>` | Cancels it; the record stays |
| `motet schedules delete <id>` | Removes it |
| `motet schedules command-types` | The core commands a schedule may target |
| `motet schedules stats` | Counts of the organization's schedules |
| `motet deploy schedules <package>` | An installed package's declared schedules: see [A declared schedule](#a-declared-schedule) |
