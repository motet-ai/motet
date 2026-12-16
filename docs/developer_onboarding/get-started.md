# Get started

Install the CLI, sign in to your organization, and get a first reply. Ten minutes, and nothing to run on your machine but the CLI.

## 1. Have a Motet to work against

You need the address of a Motet stack and a sign-in to it.

- **Your organization on the hosted service.** Motet creates the organization and gives you its address. Ask at `hello@motet.dev`, or ask whoever set yours up.
- **A stack you run yourself**, for development or evaluation: [Quick Start](./quick-start-guide.md) starts one on Docker.

## 2. Install the CLI

The `motet` command comes with the SDK. It needs Python 3.11 or newer.

```bash
pip install "motet-sdk[cli]"
```

With [uv](https://docs.astral.sh/uv/) you need no Python of your own: `uv tool install "motet-sdk[cli]"`.

## 3. Point it at your stack and sign in

```bash
export MOTET_API_URL=https://<your stack's host>
motet auth login
```

`auth login` opens a browser, and the CLI keeps the sign-in for that address. Every sample in these docs reads the same variable ([The API URL](./quick-start-guide.md#the-api-url)).

If you belong to more than one organization, choose the one your commands act in:

```bash
motet org list
motet org use acme
```

## 4. Get a first reply

```bash
motet agents list
motet chat --message "Hello. What can you do?" --stream
```

`agents list` shows the agents your organization has. `chat` talks to its default agent, which already has the built-in tools, memory and a workspace ([What an agent has on day one](./what-an-agent-has.md)).

If the organization has been quiet, the first message wakes it and may ask you to send it again a few seconds later.

## What you have

The CLI, a sign-in, and a reply from an agent you did not have to build. Next: [Build your first agent](./build-your-first-agent.md).

Publishing needs more than a member's sign-in: an admin of your organization, or a service account an admin creates for you ([From your machine to production](./from-your-machine-to-production.md#6-ci)).
