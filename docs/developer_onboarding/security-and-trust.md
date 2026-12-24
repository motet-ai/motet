# Security and trust at Motet

Motet runs your organization's agents for you. This page is for the person who reviews that before the purchase. It says how your organization's data is kept apart from everyone else's, what is encrypted and with which key, what leaves Motet and to whom, who can read your data, what record is kept, and how long data stays.

It describes the hosted service as it runs today, and each section ends with what it does not do. Motet holds no security certification, and this page is not one. A stack you host yourself is set up differently ([Secure your stack](./secure-your-stack.md)).

| You ask | Read |
|---|---|
| How is my organization kept apart from every other one? | [How organizations are kept apart](#how-organizations-are-kept-apart) |
| What is encrypted, and with whose key? | [Data at rest](#data-at-rest), [Data in transit](#data-in-transit) |
| What leaves Motet, and when? | [What leaves Motet, and to whom](#what-leaves-motet-and-to-whom) |
| What can an agent, a package or a tool server reach? | [What agents and workspaces can reach](#what-agents-and-workspaces-can-reach) |
| Who can read our data? | [Who can read your data](#who-can-read-your-data) |
| What record exists, and can it be altered? | [The audit record and the action record](#the-audit-record-and-the-action-record) |
| How long is data kept, and how is it deleted? | [How long data is kept](#how-long-data-is-kept), [Deleting data](#deleting-data) |
| What is not here? | [Not on this page](#not-on-this-page) |

## How organizations are kept apart

- **Separate virtual machines.** Everything that runs for your organization (an agent's turn, a tool server, a workspace where an agent runs code, a package you installed, the connector for people's own computers) runs in a small virtual machine, a Firecracker microVM, that serves your organization alone and does one job. No virtual machine serves two organizations.
- **Shared servers, separate machines.** Many organizations' virtual machines run on the same physical servers. The boundary between them is the server's hardware virtualization (KVM) and Firecracker. Each virtual machine is started as an unprivileged user confined to its own directory.
- **A data store of your own.** Your organization's working data (conversations, memory, tasks in progress) is held in a data store that belongs to your organization alone and runs in its own virtual machine. Your virtual machines reach it only through a gateway that checks each connection's short-lived credential and sends your organization's requests to your store and nowhere else. A request for another organization's data is refused, not redirected.
- **Your organization comes from your sign-in.** Every request is tied to the organization in the signed-in person's token. Code that stores or reads your data takes the organization from that context, never from what a caller passes in.
- **A key of your own.** Your organization has its own encryption key. A virtual machine can obtain only its own organization's key, and never a database password. Tool servers and packages written by others get no access to stored credentials and no model provider keys.
- **Network rules per machine.** Outbound traffic from each virtual machine is filtered on the server by what the machine is for. None can reach the server's control port, the cloud metadata address or private network addresses. Your data store and your tool servers cannot be reached from any other virtual machine.
- **Inside your organization.** Data is kept apart by project. A person's files, memory and conversations are theirs: colleagues see a file only when its owner shares it with the project, and a share reaches everyone working in that project. Agents read only what the person they work for may read.

[How organizations are kept apart](./how-organizations-are-kept-apart.md) draws this, and [Isolation and encryption](./isolation-and-encryption.md) gives each rule in full.

**Limits.**

- One key, which the platform uses to list tool servers, is readable by the agent virtual machines of every organization. It encrypts no organization's data.
- What a virtual machine boots from (its disk images and saved starting state) is signed with a key that never leaves a key service, and servers refuse anything unsigned. A server that runs the platform itself could still sign.
- Inside one workspace, commands share its files, shell start-up files included, so one command can change what runs before the commands after it in that workspace. Code run in a workspace can read that virtual machine's own start-up files and write to your organization's log.

## Data at rest

**Encrypted under your organization's key.** Each record is encrypted with AES-256-GCM under a key of its own, which is wrapped by your organization's key and bound to your organization, project and person, so a record moved anywhere else does not open. This covers:

- conversations, their titles and transcripts, and conversation summaries;
- memory facts;
- files you upload or agents produce, in the data stores and in object storage, and the text indexed from them for search;
- the inputs, results and saved progress of agent tasks and workflows;
- what installed packages store, and the sensitive fields of schedules;
- what the action record keeps of tool calls and replies, when it is on;
- the output of tool servers, packages and workspaces in your logs;
- the saved state of your virtual machines and your workspaces' disks when they are stored in object storage.

Search indexes over your text hold only keyed one-way transforms of words and transformed vectors, never the text itself.

**Encrypted under a platform key, not your organization's.** Stored credentials: model provider keys you add, people's sign-ins to other services, tokens they save, and your organization's own key. The refresh tokens behind people's Motet sign-ins are sealed under a key derived from the same platform key. Each stored credential is tied to its organization and owner when it is encrypted: copied to another organization or person in the database, it does not open.

**Not encrypted by Motet**, and protected by access rules and disk encryption only: metadata. That is identifiers; the names of commands, tools and agents; times, status, sizes and file names; organization and project names; people's names and email addresses; your settings; the audit record and the cost record.

**Disks.** On Motet's servers, the data partition and the virtual machines' storage are encrypted with a key sealed to the server's security chip, so drives taken out of a server cannot be read. The operating system partition is not encrypted. Saved virtual machine state on a server's own disk relies on that disk encryption, not on your organization's key.

**Limits.**

- Encryption at rest protects against lost disks and storage. It does not keep out the people who run Motet: whoever holds the platform key and the stored data can decrypt every organization's data outside the product. You cannot hold your organization's key yourself.
- Your organization's key is replaced yearly, whenever who at Motet has production access changes, and when you ask, with nothing taken offline: new data is encrypted under the new key from then on, within an hour everywhere. If a key may have leaked, an emergency replacement also moves your organization's search and workspaces to the new key; your organization is unavailable while that runs: seconds for a small organization, minutes for a large one. Each replacement is run by a person at Motet; nothing schedules it. Your organization's Audit record shows each one before it runs: who ran it, when, whether it was routine or an emergency, and the reason given. A replacement that cannot be recorded does not run.
- Replaced keys are kept, never deleted, so data encrypted before a replacement still opens with the key it was encrypted under. Someone who obtained an earlier key and the stored data could read what was encrypted under it, so an emergency replacement protects what is stored afterwards, not what was stored before.
- The key that protects the passwords of organizations' data stores cannot be replaced: if it leaked, the service would have to be wiped and set up again.
- The platform key can be replaced. It takes a short stop of the service, seconds long, and everyone who signs in through Motet signs in again afterwards. The earlier key is kept for about a week, encrypted to a key one person at Motet holds offline, so that older backups can still be restored.
- While a virtual machine runs, the data it works on is in its memory unencrypted.

## Data in transit

- Your browser, your apps and the command-line tool reach Motet over HTTPS.
- People's own computers connect over TLS, and inside that connection they hold an end-to-end encrypted session with your organization's connector, which accepts only devices registered to your people ([Device link](./device-link.md)).
- Traffic between Motet's servers travels over an encrypted private network.
- An agent's link to its workspace is TLS 1.3, keyed on a secret made for that machine's life. Messages to tool servers are each encrypted under a key made for that link.
- Calls to model providers go over HTTPS, and a service you connect must have an HTTPS address.

**Limit.** Inside one server, Motet's services reach the database and data stores over the server's private network without TLS.

## What leaves Motet, and to whom

```mermaid
graph LR
    subgraph motet [Motet]
        AG[Your agents]
        PL[Platform]
        EM[Search vectors: made here, never sent out]
    end
    AG -->|what a model call carries| MP[The model provider of each agent's model]
    AG -->|the search query| WS[Public web search engines]
    PL -->|the sound of an uploaded video| TR[OpenAI, to transcribe it]
    AG -->|what a tool call sends| SV[Services you connect]
    PL -->|invitations and account email| ML[Motet's mail provider]
```

| Who | Why | What they receive |
|---|---|---|
| The model provider of each agent's model | Model calls | What a model call carries: the conversation, instructions, tool results, files attached to the turn, image prompts. Also the background calls that pick out memory facts and summarize conversations |
| OpenAI | Transcribing a video someone uploads | The video's sound. It is sent with your OpenAI key, or with Motet's when your settings allow Motet's key for OpenAI. With neither, the video is not transcribed |
| Public web search engines | Web search, when the model's own search is not used | The search query |
| Services you connect | Tools your agents use, for example Google Workspace or GitHub | What your people's and agents' calls send them |
| Motet's mail provider | Sending email | Invitations and account email: name, email address, organization |
| The companies Motet rents servers and object storage from | Running the service | What Motet stores and runs, on encrypted disks; your content in object storage is encrypted under your organization's key |

**What does not leave.** Text is turned into search vectors on Motet's own servers, not by an outside service. Motet sends no analytics or telemetry about you to third parties.

**Whose account.** When your organization adds its own key for a model provider, calls go to that provider under your account and terms. Otherwise they use Motet's account with that provider. Your admin can require your own keys for any provider ([Model keys](./model-keys.md)).

**Limits.**

- Transcription is the one case where content goes to a provider no agent's settings named: an uploaded video's sound goes to OpenAI whichever model your agents use. Requiring your own key for OpenAI, and adding none, turns it off.
- What a provider keeps of a call is set by the agreement with that provider, yours or Motet's. Motet asks OpenAI and Meta not to store the calls it makes (`store=false`). The other providers' interfaces offer nothing to ask with.

## What agents and workspaces can reach

- **Agents** can reach the public internet through their tools, and cannot reach Motet's private network. Your admin decides, per project or agent, which tools are allowed, which wait for a person's approval and which are turned off ([Tool policy and approvals](./tool-policy-and-approvals.md)).
- **Workspaces**, where agents run code, can reach DNS and the public internet, and nothing else. A skill's workspace can be limited to no network, or to named hosts, when it is installed.
- **Tool servers** receive the credentials they need from the agent's virtual machine, sealed, and cannot reach your data store or stored credentials themselves ([Integrations and packages](./integrations-and-packages.md)).
- **People's own computers.** An agent can run commands on a person's computer only after that person installs Motet's device program and turns it on. Commands run in the operating system's sandbox, write only to the folders the person shared, and have no network unless the person lists hosts. The person approves commands their rules do not already allow.
- **Previews.** A person can open a web page served from their conversation's workspace, at an address on a separate domain. Only that person can open it: each visit starts from a one-time ticket Motet gives its signed-in owner, and nobody else's session opens it. Motet's own sign-in never reaches that domain.

**Limits.** Outbound access is not held to a list of hosts per organization: allowing a tool or a workspace allows the public internet. Motet does not detect abuse from inside an organization, for example mining or scraping from a workspace.

## Signing in, and tokens

- People sign in with an email address and password to Motet's own sign-in service. Your organization's admins invite people and choose their roles ([People and roles](./people-and-roles.md)).
- An access token lasts five minutes. A sign-in ends after 30 minutes without use and after 10 hours in all, and Manage signs a person out after 15 minutes without input. The long-lived refresh token stays on Motet's servers, sealed. The browser holds only a single-use handle in a cookie scripts cannot read, replaced at each use. A handle presented twice ends every session of that sign-in.
- Passwords are at least 12 characters and may not be the person's email address. After 10 failed sign-ins an account is locked for a minute, rising to 15 minutes while the failures continue.
- Tokens for automation (service accounts) are shown once and stored only as a hash. Each is limited to deploying or to the API, lasts 90 days unless your admin sets up to 365, and your admin can revoke it.
- Credentials people store for other services are used only by the tools and packages that person allowed, and are never shown again, to admins or to the person ([Credentials](./credentials.md)).
- Repeated failed attempts with bad tokens are rate limited.
- **Cutting a person off.** When your admin disables or removes a person, Motet refuses that person's tokens within 5 seconds, whoever issued them. Your admin can also sign a person out everywhere without disabling them: every token issued to them before that moment stops working and their sign-ins end, in every organization they belong to.
- **Your own application's users.** If you put a Motet agent in a product of your own, your admin can name that product's sign-in as one Motet accepts. Its users are then people in your organization with one narrow role: they chat and manage their own conversations, files, memory and connected accounts, and reach nothing an admin does. Motet verifies each of their tokens against the keys you named, stores no session for them, and accepts a token for at most the time your admin set: an hour by default, a day at most. Your admin can turn a sign-in off at any time ([Each user's data](./each-users-data.md)).

**Limits.**

- Two-step sign-in is not offered.
- Your own people cannot sign in to Motet's apps through your company's identity provider. That is offered only for the users of an application you build.
- Someone who knows a person's sign-in address can lock that account for up to 15 minutes by failing to sign in as them.
- Cutting a person off does not stop a request already under way, such as a reply still streaming, or work already running for them. One of a person's devices cannot be signed out on its own: signing out ends them all.
- The access token is held in the browser's storage, where script running in the page can use it while the page is open.

## Who can read your data

- **Your people** read their own content. Agents act with the reading rights of the person they work for.
- **Your organization's admins** do not read another person's files, memory or conversations by default. Under your organization's setting they can, one item at a time with a written reason, or inside a case they open with a reason and an end date. Your admins can turn this off, so that no admin reads anyone else's content at all. People are told which setting applies ([Your people's data](./your-peoples-data.md)).
- **Motet staff** follow your organization's setting exactly as your admins do. A staff read of your people's content needs a reason or a case, and is recorded in your organization's audit record, where your admins see it. When your setting is off, staff cannot read it through the product either.
- **Support requests** a person sends go only to your organization's own admins, and share only the part of a conversation the person chose. Motet staff do not receive them.

**Limit.** These rules are enforced by Motet's software and recorded in your audit record. People who operate Motet's servers and hold its keys could read data outside the product, and that would not appear in your audit record. On Motet's servers the platform key is held only by the services that serve the API and run the platform's own jobs, on the main server. It is never on the servers that run organizations' virtual machines, nor inside one. The copy of the platform key kept with the database backups is encrypted to a key one person at Motet holds offline; it is on none of Motet's servers.

## The audit record and the action record

- **The audit record.** Every command that runs is recorded: what ran, for whom, which agent, model and tool, when, how long and whether it succeeded. Prompts, tool arguments, results and credentials are never in it. Every read of a person's content by anyone else is in it, with the reason. Your admins read it in Manage, filtered by person, time and kind ([What agents did](./what-agents-did.md)).
- Each organization's rows are separated in the database, and the virtual machines that run your work can only add rows, never change or read them.
- **The action record** is off unless your admin turns it on for the organization, a project or an agent. When on, it also keeps each tool call's arguments and result and each turn's message and reply, encrypted under your organization's key. Opening an entry is a recorded read.
- **Automatic checks** can flag or block secrets, card numbers and similar data in tool calls and replies, and instructions planted in what a tool returned. They record what they found, never what was said.

**Limits.** The audit record cannot be exported from Manage. Its entries are not signed or chained, so it does not prove by itself that nobody with database access changed it.

## How long data is kept

| What | Kept | Who sets it |
|---|---|---|
| Conversations | Until the person deletes them, or the project or organization is deleted | |
| Conversation search records | 365 days by default, then deleted (the conversation stays) | Your admin |
| Memory facts | Until forgotten, or deleted after a period your admin sets (standing instructions excepted). A fact replaced by a newer one is deleted 30 days later | Your admin |
| Uploaded files, and files from chats | Until the person or an admin deletes them | |
| A conversation's workspace | Deleted with the conversation, or 7 days after it goes idle | |
| A person's own workspace | Deleted after 90 days unused by default (at most 365) | The person, within your admin's limit |
| Logs | 14 days by default (3 to 90) | Motet, per organization |
| Audit record | 365 days by default (30 to 730) | Your admin |
| Action record, when on | 90 days by default (7 to 365) | Your admin |
| Automatic check results | 90 days | |
| Cost record | 400 days | Motet |

## Deleting data

- **A person's data.** An admin can delete everything a person stored in a project at once: their files, their conversations and their memory facts. Their identifier on that project's audit rows is replaced by a one-way stand-in.
- **A project.** An admin disables a project, then deletes it. Deleting removes everything the project holds: conversations, workspaces, files, memory, saved task state, stored credentials, schedules and settings. It cannot be undone.
- **An organization.** On your request, Motet disables the organization and then deletes it: its virtual machines and their saved state, its data store, its files, logs, settings, its people directory and its encryption key, so anything still encrypted under that key can no longer be read. People's sign-in accounts are kept, since a person may belong to other organizations.

**Limits.**

- The audit record and the cost record keep a deleted person's, project's or organization's rows until their retention ends.
- Deleting a person's data does not remove their identifier from cost rows, the people directory or audit rows outside that project.
- A deleted or replaced file's old copy stays in the file store, encrypted, for up to 7 days before it is removed for good.
- Deleted data remains in database backups until those backups expire, and a backup restored from before a deletion would bring it back.

## Not on this page

This page states what the product does. It does not state:

- **Where the servers are, and the companies behind them by name.** The list of sub-processors is not published.
- **Backups, recovery and availability.** Motet states no recovery time and makes no uptime commitment.
- **Terms.** There is no published agreement or data processing agreement, and Motet holds no certification.
- **Price.** No price is published.

## Report a security problem

Report a suspected vulnerability to **security@motet.dev**. Please do not report it in a public issue.

## Where to go next

- [How organizations are kept apart](./how-organizations-are-kept-apart.md): the picture of seats, the gateway and a key per organization
- [Isolation and encryption](./isolation-and-encryption.md): each isolation rule in full
- [Your people's data](./your-peoples-data.md): the organization's privacy setting, cases, deletion and retention, as an admin uses them
- [What agents did](./what-agents-did.md): the audit record and the action record in Manage
- [Tool policy and approvals](./tool-policy-and-approvals.md): what agents may do, and the automatic checks
