# What agents did

Two records answer "what did the agents do?". One is always on and holds what ran. The other is yours to turn on and holds what was said.

| Record | Holds | On | Read by |
|---|---|---|---|
| **Audit** and **Runs** | Every step of every run: which agent, tool and model, when, how long, whether it failed. Never the content | Always | Each person for their own; admins for the organization |
| **Agent actions** | One entry for each tool call and each turn, with what was sent and returned | When you turn it on, for the organization, a project or an agent | Reviewers you assign, and admins inside a case |

Both are under **Manage › Activity**.

## What ran

**Activity › Runs** lists every run, and **Audit** every command, with who started it. [See what your agent did](./see-what-it-did.md) walks through reading one.

```bash
motet audit tasks
motet audit task task-123
```

## What was said: the action record and its reviewers

**Manage › Activity › Agent actions** keeps a record of what your agents do: one entry for each tool call and one for each turn, over the time range Activity's tabs share. It is off until you turn it on on **Manage › Oversight › Action record** (where its reviewers are assigned too), for the whole organization, a project, an agent, or an agent in one project, and you choose how long entries are kept (7 to 365 days, 90 by default). Each entry shows what happened: who, which agent, which tool and the system it reached, whether it worked, how long it took, and whether it ran under an approval. Opening an entry reads what was sent and returned: a tool call's inputs and result, or a turn's message and reply. Members where the record is on are told in Chat Explorer's Files and Memory panels.

Reviewers read the record without a case: assign a member as a reviewer for a project or an agent, and they open entries there, each read recorded in Audit and shown to the person. Members of a reviewed project are told "Agent actions in this project are reviewed by your organization." A reviewer who is not one of your admins signs in to Manage and lands on Agent actions, the only page it shows them. Reviewers never see a person's files, memories or conversation history; those stay behind a case. Your own admins can open an entry inside a case or with a reason, like any other private data.

Under the **Off** setting, entries keep only what happened, not what was said, and reviewers cannot be assigned (existing reviewers open nothing). Turning the record off in a scope stops new entries; those already kept stay until their retention. Each change is recorded in Audit.

```bash
motet action-record on --project default --days 90
motet action-record assign rita --project default
motet action-record ls --person ada
motet action-record open <entry_id>
```

## The limits

- **Nothing alerts you.** The record is there when you look. There is no notice when an agent behaves unusually or a schedule fails.
- **The audit record can be read, not exported or sealed.** There is no export built for it, and its rows are not signed.
- **With the action record off, there is no record of what an agent said.** Turning it on does not bring back earlier turns.

[Tool policy and approvals](./tool-policy-and-approvals.md#automatic-checks) has the automatic checks that flag secrets and personal data as they pass.
