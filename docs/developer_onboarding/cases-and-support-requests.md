# Cases and support requests

An organization's admin reads a person's private data in one of three ways: inside a case opened for a piece of work, with a reason given for one read, or because the person sent part of a chat to support. This page is how to do each, and what is recorded. [Your people's data](./your-peoples-data.md) has the setting that decides whether an admin can read at all.

## Cases: one reason for a piece of work

Most reads belong to a piece of work: someone leaves and their files are handed over, an investigation, a support ticket. Rather than typing a reason at every click, open a **case** on **Manage › Privacy › Cases**:

- a **name** and a **reason** (5 to 500 characters);
- **who it covers**: named people, or everyone in a project;
- **how long**: 7 days by default, at most 30; you can renew it, and any admin can close it.

While your case is open you open the covered people's private files, memories and conversations without being asked again; each read is recorded under the case. Only the admin who opened a case reads under it. Opening, renewing and closing are recorded too. No case can be opened while the setting is off, and an open case gives no access once it is turned off.

```bash
motet cases open --name "Departure: Ada" --reason "HR ticket 88, hand-over" --person ada
motet cases ls
motet cases close <case_id>
```

Outside a case, a single read asks for a reason for that one read.

### Diagnostics: recording more while you investigate

When a problem needs more than the usual record (which steps a task took, what each was given and returned), add **diagnostics** to a case, or open a case with diagnostics only. While it lasts (24 hours by default, at most 7 days, renewable), every command in the case's project, or in the whole organization for a case naming people, is recorded with its inputs and result sealed. Diagnostics reads nothing on its own: reading what it recorded still needs access (the person, a case covering them, or a reason). So it can be opened even when admin data access is off. What it recorded is kept 7 days after it ends, then deleted; deleting a conversation or a person's data deletes it too.

```bash
motet cases open --name "Slow turns" --reason "Support ticket 92" --project default --no-access --diagnostics-hours 24
motet cases diagnostics <case_id> --hours 48
motet cases end-diagnostics <case_id>
```

On **Manage › Activity › Runs**, a step's **Show inputs and result** reads that step's content: yours directly, another person's inside a case covering them or with a reason (both recorded). It is there for a few minutes after the step runs, and for as long as diagnostics kept it.

## Searching inside a case

Inside an open case you can search the covered people's **files** or **conversations** by meaning (**Manage › Privacy › Cases › Search**). Results name the matching files and pages, or the matching conversations and the days; never a snippet or a passage. Your query is recorded for each person searched. Memory facts are not searched: a fact is one sentence, so a hit nearly is the fact; use the Memory view instead.

```bash
motet cases search <case_id> "the Northwind renewal" --kind files
```

## When a person asks for help: Send to support

A person who needs help with a chat sends part of it to you from Chat Explorer's **Send to support** button (the headset icon in the header). They choose one turn, the turns up to it, or the whole conversation, tick any files those turns used, and write what they need. They see exactly what will be shared before they send it, and can withdraw it at any time; it ends after 30 days.

Requests arrive on **Manage › Privacy › Support requests**, for your organization's admins only (platform staff do not read them). **Pick up** a request to read it: the first admin to open it holds it, and only that admin reads it after. You see the turns the person chose, nothing later, and open the files they ticked without giving a reason. This works under either setting, because the person chose to share. Picking up, each read and closing are recorded in Audit; **Close** a request when you are done.

```bash
motet support ls
motet support show <request_id>
motet support close <request_id>
```

A person can do the same from a terminal: `motet support preview <conversation_id>`, then `motet support send <conversation_id> --turn <turn> -m "What went wrong"`.

## The limits

- **A case is one admin's.** Only the admin who opened it reads under it, and it lasts 30 days at most before it must be renewed.
- **No case gives access while admin access is off.** A case with diagnostics only can still be opened, and support requests still work.
- **Search inside a case names where a match is, never the passage**, and does not search memory facts.
- **A support request ends after 30 days**, and the person can withdraw it sooner.

## Where to go next

- [Your people's data](./your-peoples-data.md): the setting, what you see without a case, deletion and retention
- [What agents did](./what-agents-did.md): the audit record, where every read on this page appears
- [When something goes wrong](./when-something-goes-wrong.md): what to do when a person says an agent is stuck or wrong
