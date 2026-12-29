# People and roles

Invite your people, give them roles, and take both away again. It is all on **Manage › Organization › People**.

![The People page: each member with their role, duties, devices, connected services and when they were last seen](../images/manage-people.png)

## Invite someone

**Invite people** mails a link to join your organization. You choose their role as you invite them; it takes effect when they accept.

```bash
motet people invite ada@example.com --first-name Ada
motet people invite grace@example.com --admin
motet people invitations          # not yet accepted
motet people resend ada@example.com
motet people cancel ada@example.com
```

## Roles

| Role | Can |
|---|---|
| **Member** | Chat with agents, keep their own files, memory and conversations, connect their own accounts |
| **Admin** | Everything in Manage for this organization: people, tools, policy, budgets, privacy |
| A role you name | Nothing by itself. An agent can require it, so only people who hold it may use that agent |

Roles belong to one organization. An admin of another organization is a member here until you make them more.

**Change roles** on a person's row, or:

```bash
motet people grant ada@example.com tenant-admin
motet people grant ada@example.com finance
motet people revoke ada@example.com finance
```

## Duties

Two jobs are given to a person separately from their role, and shown in the **Duties** column:

- **Approver**: decides the requests your tool policy holds for approval. Assigned on the Tool policy page, for a project or an agent ([Tool policy and approvals](./tool-policy-and-approvals.md)).
- **Reviewer**: reads the record of what agents did. Assigned on the Action record page ([What agents did](./what-agents-did.md)).

Neither needs to be an admin. An approver who is not one sees only Approvals in Manage.

## Remove someone

**Remove** on their row, or `motet people remove ada@example.com`. They can no longer sign in to your organization, their credentials stop being used at once, and within 5 seconds a browser or CLI they are still signed in with is refused. Work of theirs that is already running finishes.

To sign someone out everywhere without removing them (a lost laptop, a token that leaked), use `motet grants sign-out <principal_id>`: everything they are signed in with stops working and they sign in again.

A removal can be undone: `motet people restore ada@example.com`. Deleting what they stored is a separate, deliberate step ([Your people's data](./your-peoples-data.md#deleting-all-of-a-persons-data)).

## What else the page shows

- **Devices**: how many of their own computers a person has connected for agents to use.
- **Services**: the outside accounts they have connected, and whether any needs connecting again (`motet people services`).
- **Last seen** and **First seen**.

## Projects

A project is a workspace inside your organization, with its own conversations, memory and files. Add them on **Organization › Projects**.

## The limits

- **Everyone in your organization can work in every project.** A project has no member list of its own.
- **There is no finer permission than admin or member.** A role you name restricts who may use an agent, not what they may do in Manage.
- **Your staff sign in with the account they were invited to.** Manage has no page for connecting your company's own identity provider for them.
- **The users of an application you build are not listed here.** They are on **Organization › App sign-ins**, under the sign-in that brought them ([Each user's data](./each-users-data.md)).
