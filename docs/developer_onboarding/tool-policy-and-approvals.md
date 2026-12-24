# Tool policy and approvals

Decide what your agents may do, and put a person's yes in front of the actions that matter. It is under **Manage › Oversight**.

![The Tool policy page: rules for tools, the setting for tools a model's provider runs itself, and the approvers](../images/manage-tool-policy.png)

```mermaid
graph LR
    A[An agent calls a tool] --> B{Your rules}
    B -->|Allow| C[It runs]
    B -->|Needs approval| D[The turn waits for an approver]
    B -->|Deny| E[It never runs]
    D -->|Approved| C
    D -->|Rejected, or 24 hours pass| E
```

With no rules, every tool is allowed.

## Rules and approvals

**Manage › Oversight › Tool policy** sets rules for your agents' tools: a tool (`mcp.github.create_issue`), a group (`mcp.github.*`) or every tool (`*`), in one project or all, for one agent or all. **Allow**, **Needs approval** or **Deny**; when several rules match, the strictest wins, and a tool no rule names is allowed. A denied tool never runs. If someone asks for it, the agent tells them your organization has turned it off, so it does not look like a fault, and members see a line in Chat Explorer's Files and Memory panels saying some tools are turned off in their project (and, when some need approval, who sees those calls). Every change is recorded in Audit.

When an agent calls a tool that needs approval, the person's turn waits and they are told: "This action needs approval. Approvers in your organization will see its details." The request appears on **Manage › Oversight › Approvals**. Review it to see the call and its arguments (your read is recorded), then approve it, changing the arguments first if needed, or reject it with a note the agent reads. The person's chat continues either way. A request nobody decides in 24 hours is refused. A workflow's step works the same way, whether a chat runs the workflow or it runs on its own (from the API or a schedule): the run waits, and approving lets the step run. A step the workflow's author marked to confirm first can also be confirmed by the person running the workflow. A sub-agent's call works the same way too: the sub-agent waits, the chat says a sub-agent's action needs approval, and once it is decided the sub-agent finishes and the agent answers with every sub-agent's results. Approvals work under either admin data access setting, because the person was told.

Approvers are not told by Motet on their own: each request and decision is an event (`core.approval_requested`, `core.approval_decided`), so a small event handler can post it to your team's chat or mail; the [Events and event handlers](./sdk-events.md#event-handlers) has one. Assign approvers on the Tool policy page, per project or agent. Until a project has an approver, your organization's admins approve there. An approver may approve a call from their own chat. An approver who is not one of your admins signs in to Manage too: it opens on Approvals and shows them nothing else. Approvals also shows the last 30 days: how many were approved, rejected and expired, and how long a decision took.

```bash
motet tool-policy add "mcp.github.*" approve --project default --note "Writes to GitHub"
motet approvals ls
motet approvals approve <approval_id> --note "Looks right"
```

**Provider tools.** Some models can run tools themselves, inside the provider, such as their own web search. Those calls happen outside Motet, so on the Tool policy page they are **Denied** by default: your agents then use Motet's own tools for the same work (web search still works, through `core.web_search`), and your rules, approvals, checks and the action record all apply. **Allowed**, for the organization, a project or an agent, is faster, but those calls cannot wait for approval or be blocked; they are recorded and flagged after they run, and members are told. Your rules still apply by name: a rule that denies `anthropic.web_search` (or `anthropic.*`, or `*`) keeps that tool off even where provider tools are allowed.

```bash
motet tool-policy provider-tools-set allowed --agent research.bot
```

## Automatic checks

**Manage › Oversight › Checks** runs automatic checks on what your agents send and receive. They read content as it passes and record only what they found, never the content:

- **Secrets**: keys, tokens and private keys (cloud and API keys, GitHub and Slack tokens, signed tokens) in what the agent sends to a tool, or in its reply.
- **Personal data**: card numbers, social security numbers and bank account numbers (IBANs) in the same places. Emails and phone numbers are not flagged, because tools legitimately take them.
- **Injection in tool results**: web pages, files and other tools' results that try to give the agent instructions (to ignore its instructions, to send data somewhere, to call tools). This one asks a small model about each result from outside your organization, so it costs a little and adds a moment to those calls. It also reads what the agent's own code prints and the files it reads in a chat where a member gave that code one of their accounts: with their GitHub account the code can fetch an issue or clone a repository, and that text is where such an instruction would be planted. Turn it on before members start giving agents' code their accounts.

Each check is **Off**, **Flag** or **Block**, for the whole organization or for a project or an agent (the most specific setting applies). Secrets and Personal data start at Flag; Injection in tool results starts Off. **Flag** records the hit. **Block** also stops the tool call, or withholds the tool's result from the agent, and the agent tells the person why. A reply is only ever flagged, since the person has already seen it. Members are told which checks are on in Chat Explorer's Files and Memory panels.

The **Flags** list shows what was found: when, whose turn, which agent, what kind of thing and where. To see the turn itself, open its entries on Agent actions (the action record must be on there); that read is recorded like any other. Each hit is also a `core.check_flagged` event, so a handler can post it to your team's chat, as with approvals.

```bash
motet checks set secrets block
motet checks set tool_injection flag --project default
motet checks flags
```

## Which agent's settings apply

A rule, a check, the provider-tool setting or an approver set for one agent applies to everything that agent does in a turn: its own tool calls, the sub-agents it starts and any workflow it runs. When it calls another agent (a hand-off, or a workflow step that runs an agent), that agent works under its own settings, and the first agent is back under its own when the call returns. A workflow that someone runs directly, or that a schedule runs, belongs to no agent: your project's and organization's settings apply to it.

Nothing a workflow, a bundle or a schedule writes can change which agent's settings apply. An agent's name on a workflow's `core.agent_loop` step is a label for the run.

## The limits

- **A rule cannot name a role.** It applies to everyone, to one project or to one agent, not to "people in finance".
- **Approvers are not notified.** A request waits on the Approvals page until someone looks, unless your team wires the approval events to its own chat or mail.
- **Tools a model's provider runs itself cannot wait for approval or be blocked.** That is why they are denied until you allow them.
