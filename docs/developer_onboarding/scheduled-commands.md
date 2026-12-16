# Run work on a schedule

For the builder whose agent or command has to run when nobody is asking: tomorrow at nine, every weekday morning, every half hour. This page shows how to create a schedule, give it an end, pause or cancel it, and find out why one stopped. Every keyword, status, route and command is in the [Schedules reference](./schedules-reference.md).

## Choose how the schedule is made

| Who makes it | How | Whose it is |
|---|---|---|
| A person, in a chat | They ask an agent ("send me this every Monday"). The agent calls `core.schedule_command`, and the person approves the schedule before it exists | The person's, listed under **Automations** in Chat Explorer |
| Your bundle's code | `motet.schedules.create(...)` inside a command or a tool | The person the command runs as, or one of the bundle's service principals |
| An `app` bundle, for every organization that installs it | One file for each schedule, `schedules/<name>.yaml` | The bundle's |
| You, from a terminal or the API | `motet schedules create`, or `POST /api/v1/schedules/` | Yours |

## Create one from your code

The first three arguments are the command to run, its data, and the kind of schedule: `"delayed"` runs once and `"recurring"` repeats.

```python
from motet_sdk import BaseCommandData, MotetContext, motet

class StartDailyReportData(BaseCommandData):
    prompt: str = "Generate daily sales summary for yesterday"

@motet.command()
def start_daily_report(data: StartDailyReportData, motet: MotetContext) -> dict:
    """Ask for the report every weekday at 9:00 in New York."""
    result = motet.schedules.create(
        "core.agent_turn",
        {"messages": [{"role": "user", "content": data.prompt}]},
        "recurring",
        name="Daily Sales Report",
        cron_expression="0 9 * * MON-FRI",
        timezone="America/New_York",
    )
    return {"schedule_id": result["schedule_id"]}
```

A cron expression has five fields: minute, hour, day of month, month, day of week. Without `timezone` it is read in UTC. To repeat at a fixed gap instead, pass `interval_seconds=1800`. To run once, use `"delayed"` with `delay_seconds=7200` or a `scheduled_at` time.

Give it a name: the name is how you find the schedule in a list. A failure raises `CommandExecutionError` and creates nothing.

The same schedule from a terminal, read in UTC:

```bash
motet schedules create --command-type core.agent_turn \
  --command-data '{"messages": [{"role": "user", "content": "Daily sales summary"}]}' \
  --schedule-type recurring --cron "0 9 * * MON-FRI" --name "Daily Sales Report"
```

## What it can run, and as whom

A schedule runs a core command any member of an organization may run (an agent turn, a tool, a workflow, a model call) or one of your bundle's own commands, `<bundle>.<command>`. The reference has [the full rule](./schedules-reference.md#what-a-schedule-can-run).

Each run is its owner's: the person your command was running as when it created the schedule. The run carries the roles that person holds when it fires, so a role taken away stops applying at the next run. To run as the bundle instead of a person, pass `run_as` with one of the bundle's [service principals](./sdk-permissions-and-credentials.md#running-a-schedule-as-a-service-principal).

## Give it an end

A recurring schedule runs until it is cancelled or reaches a limit you set when you create it:

```python
motet.schedules.create(
    "core.agent_turn",
    {"messages": [{"role": "user", "content": "Hourly check"}]},
    "recurring",
    cron_expression="0 * * * *",
    max_executions=720,                      # 30 days of hourly runs
    recurring_until="2027-01-31T00:00:00Z",  # or this time, whichever comes first
)
```

The run that reaches a limit marks the schedule `completed`.

## Pause, resume, cancel

From the bundle that created it:

```python
motet.schedules.suspend(schedule_id)   # paused until you resume it
motet.schedules.resume(schedule_id)
motet.schedules.cancel(schedule_id)    # never fires again; the record stays
motet.schedules.delete(schedule_id)    # the record goes too
```

Changing a schedule needs `schedules: manage` in the bundle's permissions. A bundle sees and changes only the schedules its own code created.

From a terminal the same four are `motet schedules suspend`, `resume`, `cancel` and `delete`, each with the schedule's id. A person pauses or deletes their own under **Automations** in Chat Explorer.

A schedule's timing and limits cannot be changed once it exists. Delete it and create it again.

## Declare a schedule in an app bundle

A product's fixed schedules (a weekly report, a nightly sync) ship in its `app` bundle, one file each. Installing the bundle creates them for the organization. An upgrade updates them by name and an uninstall cancels them.

<!-- docs-validate: skip -->
```yaml
# schedules/weekly-pipeline-report.yaml
name: weekly-pipeline-report
description: Monday summary of open deals
target: core.agent_turn
data:
  agent_id: sales.assistant
  messages: [{role: user, content: "Summarise last week's pipeline changes."}]
when:
  cron: "0 9 * * MON"
  timezone: America/New_York
run_as: sales/reporter
```

`motet bundle lint` checks the file's shape, and publish checks the rest. The organization's admin may pause a declared schedule or change its timing, in Manage under **Schedules** on the installed package or with `motet deploy schedules`. Both are kept across upgrades. Every field is in the reference, under [A declared schedule](./schedules-reference.md#a-declared-schedule).

## When a schedule stops running

A run fails when its command ends in an error or cannot be sent to a worker. After three failed runs in a row a recurring schedule ends `failed`. A one-time schedule ends `failed` when its run fails. It does not run again until someone resumes it.

When a schedule ends `failed`, Motet mails its owner. One mail every 10 minutes at most lists every schedule of theirs that stopped since, with a link to Automations in Chat Explorer. The mail does not say why a schedule stopped; that is on the schedule, after sign-in. A bundle's own schedule mails the organization's admins instead, with a link to Manage. A person your app's own sign-in signs in is never mailed: your app hears instead, through the `core.schedule_stopped` event on the organization's event bus ([the event catalog](./sdk-events.md#the-event-catalog)), which a bundle's event handler or your backend can act on. To see why and start it again:

```bash
motet schedules get <schedule_id>      # status, consecutive_failures, last_error
motet schedules resume <schedule_id>   # after you fix the cause
```

Resume starts a failed schedule again with its failure count at 0: a recurring one at its next time, a one-time one right away. Each run is also a row in the command history, like any other command.

## The limits

- No schedule fires more often than once a minute. `interval_seconds` is at least 60, and a cron expression has no seconds field.
- A person may have 50 schedules that can still run, and an organization 2,000. A create past a cap raises `CommandExecutionError`. A bundle's declared schedules are not counted.
- A fire is skipped while the schedule's last run is still running.
- There are no conditional schedules. Run a recurring schedule whose command checks the condition and returns early when it does not hold.
- A schedule that ends `failed` mails its owner (or, for a bundle's own schedule, the organization's admins) at most once every 10 minutes. Nobody can turn the mail off.
- An agent's `core.schedule_command` waits for the person's approval in Chat Explorer. It is refused where nobody can be asked: inside a scheduled run, and through the OpenAI-compatible API. An admin can allow it by name with a [tool-policy rule](./tool-policy-and-approvals.md).

## Where to go next

- [Schedules reference](./schedules-reference.md): every keyword, status, limit, route and command.
- [Build a workflow](./building-workflows.md): schedule several steps as one command, `core.workflow_execution`.
- [Events and event handlers](./sdk-events.md#event-handlers): run when something happens instead of at a time.
- [Example bundles](./example-bundles.md#background-thinker--scheduled-commands-for-autonomous-reflection): `background-thinker`, a complete bundle that creates, finds and cancels its own schedules.
