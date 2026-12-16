# Integrations and packages

Two things give your agents more to work with: an **MCP server**, which connects an outside system, and a **bundle**, a package of agents, tools or skills someone published. You turn both on under **Manage › Tools and skills**, and you see what each can do before you do.

```mermaid
graph LR
    A[Choose it] --> B[See what it can do]
    B --> C[Decide which tools are on,<br/>and which need approval]
    C --> D[Turn it on]
    D --> E[Agents can use it]
```

## Add an MCP server

On **MCP servers** there are two places to start.

**The gallery** lists servers ready to install, GitHub, Google Workspace and a browser among them. **Install**, then review.

**Add MCP server** connects any server a product hosts at an `https` address: enter the URL, let Motet check it, sign in or give a key, review its tools, turn it on. [Add an MCP server](./add-an-mcp-server.md) has each step, and servers from an image or a package.

```bash
motet mcp gallery list
motet mcp gallery add github
motet mcp server check https://mcp.example.com/mcp
motet mcp server add crm --url https://mcp.example.com/mcp
```

### The review

Before any agent can use a server, you see every tool it offers and decide, tool by tool:

- **on** or **off**: whether agents are offered it at all;
- **needs approval**: whether a person must say yes each time ([Tool policy and approvals](./tool-policy-and-approvals.md)).

When a server later changes its tools, the new ones stay off until you review again, unless you chose to trust that server to change ([When a server's tools change](./when-a-servers-tools-change.md)).

### Whose access it uses

The gallery says how each server signs in. **Each person's own token** means every person connects their own account, and an agent working for them sees what they may see and nothing more. Otherwise one key serves the organization.

## Install a bundle

**Bundles** lists the packages your organization may install: your own team's, and any a publisher has offered you. **Install** shows a confirmation first, and that confirmation is your consent. It lists in plain terms what the package's code may reach beyond its own parts: which tools, commands, agents and credentials, and its level of access to memory, files, conversations, models and schedules.

A later version that asks for more shows what changed before you accept it. **Roll back** puts back a version you ran before, and **Uninstall** removes it.

```bash
motet deploy packages
motet deploy install sales
motet deploy rollback sales --version <bundle_version> --yes
motet deploy undeploy sales --yes
```

## Where it applies

A tool rule can cover the whole organization, one project or one agent, so "installed" need not mean "everyone can use it" ([Tool policy and approvals](./tool-policy-and-approvals.md)).

## The limits

- **An MCP server must be on a public address.** Agents cannot reach a system inside your private network.
- **A server someone else runs can change what its tools do.** The review covers the names and descriptions it showed you.
- **A package's code runs on a seat of its own**, apart from your agents and from other packages. What you consent to is what it may ask Motet for, not what it does with the answer.
