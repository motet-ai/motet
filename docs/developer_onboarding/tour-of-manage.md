# A tour of Manage

Manage is the admin console. It is at `/manage/` on your Motet address, and you sign in with the same account you chat with.

![Manage, on the People page: the menu on the left, the organization's members with their roles on the right](../images/manage-people.png)

*Manage as an organization's admin sees it. The menu on the left is grouped by job.*

## The menu

| Group | Pages | You go there to |
|---|---|---|
| **Home** | | See the last day at a glance: turns, runs, failures, approvals waiting |
| **Activity** | Runs, Logs, Audit, Agent actions | Find out what happened: a run's steps, what code printed, who did what |
| **Oversight** | Approvals, Tool policy, Checks, Action record | Decide what agents may do, and answer requests for approval |
| **Privacy** | Settings, Cases, Support requests | Set who may read people's data, and read it when you must |
| **Agents** | Agents, Surfaces, Models | See which agents your people can use, and on what models |
| **Automations** | Schedules, Event handlers, Workflows | See and stop work that runs without a person |
| **Tools and skills** | Tools, Skills, Bundles, MCP servers, Devices, Commands | Install integrations and packages, and review what they can do |
| **Data** | Memory, Files, Conversations | See what is stored, by its metadata |
| **Credentials** | Credentials, Services, Model keys | Hold your organization's keys and see what people have connected |
| **Cost** | Spend, Compute time, Model calls, Budgets | See what was spent and by whom, and set limits |
| **Organization** | Projects, People, App sign-ins, Settings | Add projects and people, give roles, and connect the sign-in of an application you build |

An entry's pages are tabs across the top. **Help**, in the header, holds this documentation and the API reference.

## Who sees what

- **An admin** sees everything above, for their own organization.
- **An approver** who is not an admin sees only Approvals.
- **A reviewer** who is not an admin sees only Agent actions.
- **Anyone else** is told Manage is for administrators.

If you belong to more than one organization, **Switch organization** in the account menu (top right) changes which one the tab works in. Your role in one organization gives you nothing in another.

## A first day

1. Invite your people: [People and roles](./people-and-roles.md).
2. Add your organization's own model keys: [Model keys](./model-keys.md).
3. Turn on the integrations they need: [Integrations and packages](./integrations-and-packages.md).
4. Decide which actions need an approval: [Tool policy and approvals](./tool-policy-and-approvals.md).
5. Set a budget: [Spend and budgets](./spend-and-budgets.md).
6. Choose who may read people's data: [Your people's data](./your-peoples-data.md).

## From a terminal

Everything Manage does, the `motet` CLI does too, signed in as the same admin ([CLI reference for admins](./cli-for-admins.md)). Each page in this section shows the command beside the action.
