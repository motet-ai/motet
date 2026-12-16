# When something goes wrong

Where to look, what you can stop, and who to reach.

## A person says an agent is stuck or wrong

1. **Find the turn.** **Manage › Activity › Runs** lists every run in your organization. Narrow it by time, and by what started it.
2. **Read its steps.** Open the run: each step with what it acted on, how long it took, and its error if it had one. This shows what ran, not what was said.
3. **Read what code printed.** **Activity › Logs** has the output of packages, MCP servers and workspaces.

```bash
motet audit tasks
motet audit task task-123
motet logs --since 30m
```

If you need the words themselves, the person can send you the conversation ([Your people's data](./cases-and-support-requests.md#when-a-person-asks-for-help-send-to-support)). That is quicker and kinder than opening it yourself.

| What they say | Usually |
|---|---|
| "It says I've reached a limit" | A budget: **Cost › Budgets** ([Spend and budgets](./spend-and-budgets.md)) |
| "It says this action needs approval" | A request waiting on **Oversight › Approvals** |
| "It says the tool is turned off" | A deny rule on **Oversight › Tool policy** |
| "It asks me to sign in again" | Their own connection to a service has expired; they reconnect it themselves |
| "The first message took a while" | The organization was asleep and woke for them. The next is quick |
| "It stopped halfway" | The turn spent its budget of steps or cost; the run's last step says which |

## What you can stop

| To stop | Do |
|---|---|
| A run in progress | **Cancel** on the run, in **Activity › Runs** |
| Work that runs by itself | **Automations › Schedules**: suspend or delete it (`motet schedules suspend <id>`) |
| One tool, for everyone or for one agent | A deny rule on **Tool policy** (`motet tool-policy add "mcp.github.*" deny`) |
| An integration | Remove it on **Tools and skills › MCP servers**, or uninstall the package on **Bundles** |
| A person | **Remove** on **Organization › People**; their sign-ins stop being used at once |
| Spending | A limit on **Cost › Budgets**; calls are refused once it is reached |

## What you are told, and what you are not

Motet does not message an organization's admins. There is no notice when a budget is nearly spent, when an agent behaves unusually, when a schedule fails, or when an approval has been waiting. Everything is on the pages above when you look.

Requests and decisions on approvals, check findings and package audit findings are each published as an event, so a small event handler your team writes can send them to your own chat or mail ([Events and event handlers](./sdk-events.md#event-handlers)).

## Who to reach at Motet

- **A security problem**: `security@motet.dev`.
- **Anything else**: `hello@motet.dev`.

Send the run's id (from Activity › Runs) and the time.
