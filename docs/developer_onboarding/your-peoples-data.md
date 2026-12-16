# Your people's data

![The Privacy page: the setting for admin access to people's data, file sharing by project, open cases, and how long each kind of record is kept](../images/manage-privacy.png)

People in your organization keep private files, memories and conversations in Motet. This page is for the organization's admins: what you can see of that data, how you read it when you need to ([Cases and support requests](./cases-and-support-requests.md)), how every read is recorded, and how to promise your members that nobody reads it at all.

## What is private and what is not

- **A person's own data is private**: the files they upload, the files their chats produce (tool results, generated images), the facts agents remember about them, their conversations (with their titles, which are their first message), the inputs and results of what they asked agents to do, and what a bundle, MCP server or workspace printed while serving them.
- **A file they share with a project is the project's**: everyone working in that project can search and read it. Sharing is per file and per person; who may share is the project's file sharing setting (members, only admins, or nobody), on **Manage › Organization**.
- **Metadata is not content**: a file's name, kind, size and date; a fact's kind, source and dates; a conversation's agent and dates. Admins see metadata; content is read only as described below.

Agents never read another person's private data, whoever is chatting: an admin's own chats find exactly what any member's do.

## The organization's setting

One setting covers files, memories and conversations, on **Manage › Privacy**:

| Setting | What admins (and platform staff) can do |
|---|---|
| **Inside a case or with a reason** (the default) | See that people's private items exist (metadata), and open one inside a case that covers the person or by giving a reason for that one read. Every read is recorded before anything is shown. |
| **Off** | Nothing of anyone's private data. Admins see per-person totals only (how many files and bytes, facts, conversations). An admin can still delete all of a person's data with a reason. |

Changing the setting asks for a reason and is recorded in Audit. Members are told the setting: Chat Explorer's Files and Memory panels show a row of small tags at the top (such as **Admins: with a reason**), each with its full sentence on hover, and an application built on Motet reads the same labels and sentences from `GET /api/v1/privacy/notice` (`tags`).

```bash
motet privacy notice
motet tenants admin-data-access acme off --reason "Works council agreement"
```

## Files, memories and conversations

| Where | What you see | What needs a case or a reason |
|---|---|---|
| **Manage › Data › Files** | Every person's files in the project (uploads, tool results from their chats, generated images): name, owner, source, kind, size, date, private or shared | Opening or deleting another person's private file |
| **Manage › Data › Memory** | Each person's facts by kind, source, status and dates | Viewing their text, exporting them for the person's own request, forgetting them |
| **Manage › Data › Conversations** | Each person's conversations: agent, started, last activity (never the title) | Opening one (the transcript and its title, read only), exporting it, deleting it |
| **Manage › Activity › Logs** | What ran for the organization: runtime lines, start and stop, blocked network requests, and the output of your own commands | What a bundle, MCP server or workspace printed while serving another person (held back and counted; a case covering them opens it, or a reason for one command) |

Files someone shared with the project open like any project member's read. Your own data is yours to open, as always.

[Cases and support requests](./cases-and-support-requests.md) is how to open a case, give a reason, or pick up what a person sent you.

## Deleting all of a person's data

When an account closes or a person asks to be forgotten, delete their files, conversations, memory facts and connected accounts in a project in one action on **Manage › Privacy**, with a reason. A connected account is removed when it is that project's own (one that serves every project stays), and a sign-in is revoked at its service. The same action replaces their id on the project's Audit rows so far with a one-way stand-in (`redacted-` and 32 characters): the rows stay for their retention, still grouped as one person's, and someone who knows the id can find them. It works under either setting (removing data does not read it), is recorded before anything is deleted, and cannot be undone. `--keep-files`, `--keep-conversations`, `--keep-facts`, `--keep-accounts` and `--keep-audit-ids` leave a part out.

```bash
motet privacy delete-person ada --reason "Account closed, ticket 91"
```

## How long data is kept

**Manage › Privacy › Retention** lists how long each kind of record is kept and who sets it: conversation search records and memory facts (your memory policy; facts older than its `retention_days` are deleted within 6 hours, standing instructions kept), uploaded files (until deleted), files from chats (screenshots, generated images and files tools wrote: kept until the person deletes them, one at a time, all at once, or with the chat when they choose to), seat logs (set per organization by the platform), the Audit record (yours to set, from 30 days up to 730; 365 unless you change it: **Change** on its row, or `motet tenants audit-retention <org> <days>`; a shorter period deletes older rows at the next pass), cost history. `motet privacy retention` prints the same.

## Seeing who read what

**Manage › Activity › Audit** has two views over these records:

- **Access to people's data**: every read of a person's private data by someone else, on a case, a reason, a support share, an approval or a review: who, whose, on what basis, under which case, and why. Filter by person, reader, basis or case; each case links to its reads.
- **File activity**: every open and download of a file by someone other than its owner, shared files included, for security review ("what did this person download?").

Platform staff follow your setting like your own admins (support requests aside: those are your admins' only), and their reads appear on your organization's Audit page.

## The limits

- **The setting is a promise kept by the product.** The setting is enforced by Motet's software and its Audit record. Content is encrypted under your organization's key, which the platform holds, so the setting is a promise kept by the product, not by keys only you hold.
- **Deleting a person's data cannot be undone**, and their earlier Audit rows stay for their retention under a stand-in id.
- **You do not set how long logs are kept.** Motet sets it for your organization.

## Where to go next

- [Cases and support requests](./cases-and-support-requests.md): open a case, record more while you investigate, search inside a case, and answer a person's request for help
- [What agents did](./what-agents-did.md): the audit record and the action record
- [Security and trust at Motet](./security-and-trust.md#who-can-read-your-data): the same rules, as a reviewer reads them
