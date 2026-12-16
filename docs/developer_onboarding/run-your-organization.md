# Run your organization

Roll agents out across the company, and stay in control. You decide who is in, what agents may do, what they may spend and what is kept. Motet runs the rest.

```mermaid
graph LR
    subgraph you [You decide, in Manage]
        P[People and roles]
        T[Tools and integrations]
        R[What needs approval]
        B[Budgets]
        D[What is kept, and who may read it]
    end
    subgraph motet [Motet does]
        E[Enforces it on every turn]
        K[Keeps the record]
        M[Meters every model call]
        O[Runs and patches the service]
    end
    you --> motet
```

This section is for an organization's admins. Everything in it is done in **Manage**, the admin console at `/manage/` on your Motet address, and each page gives the `motet` command for the same action.

## What you can count on

- **You turn on tools and integrations for the whole organization, one project or one agent**, after seeing what each can do ([Integrations and packages](./integrations-and-packages.md)).
- **Your people's data follows your rules**: what an admin may read, how deletion works, how long things are kept ([Your people's data](./your-peoples-data.md)).
- **You install and patch nothing.** The service is Motet's to run.

And with a limit you should know first:

- **You decide what agents may do, and put a person's yes in front of the risky actions.** A rule cannot name a role, and approvers are not notified unless you wire that up ([Tool policy and approvals](./tool-policy-and-approvals.md)).
- **You track what models cost, across the organization and by person, and cap it.** There is no budget for a project, a team or an agent, and nobody is sent a notice before a limit is reached ([Spend and budgets](./spend-and-budgets.md)).
- **You give your people their roles.** There are two levels, admin and member, plus roles you name yourself for agents to check ([People and roles](./people-and-roles.md)).
- **You see what agents did and said, and someone reviews it.** Nothing alerts you to unusual behavior; the record is there when you look ([What agents did](./what-agents-did.md)).

## The path

| # | Page | What you have at the end |
|---|---|---|
| 1 | [A tour of Manage](./tour-of-manage.md) | Where everything is |
| 2 | [People and roles](./people-and-roles.md) | Your people invited, with the right roles |
| 3 | [Model keys](./model-keys.md) | Your organization's own keys with each provider |
| 4 | [Integrations and packages](./integrations-and-packages.md) | The tools your people need, reviewed and turned on |
| 5 | [Add an MCP server](./add-an-mcp-server.md) | An outside system connected, its tools reviewed and turned on |
| 6 | [Tool policy and approvals](./tool-policy-and-approvals.md) | Rules for what agents may do, and who approves |
| 7 | [What agents did](./what-agents-did.md) | The record of agents' actions, and reviewers for it |
| 8 | [Spend and budgets](./spend-and-budgets.md) | Limits set, and spend by person |
| 9 | [Your people's data](./your-peoples-data.md) | The privacy setting chosen; deletion and retention understood |
| 10 | [Cases and support requests](./cases-and-support-requests.md) | How to read a person's data when you must, with a record |
| 11 | [Credentials](./credentials.md) | Where secrets live and who can use them |
| 12 | [When something goes wrong](./when-something-goes-wrong.md) | Where to look, what you can stop, who to reach |

Reviewing Motet before you buy? [How organizations are kept apart](./how-organizations-are-kept-apart.md) is the place to start.
