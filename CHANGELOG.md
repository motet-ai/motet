# Changelog

All notable changes to the Motet project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.1] - 2026-12-29

**Upgrading from 0.7.0:** a script that publishes bundles as `motet-admin`
must now say which organizations they are for (see Changed). An organization's
own admin, and the bundles you have installed, need no change.

### Changed

- **A platform admin says which organizations a bundle is for.** Publishing
  as `motet-admin` without naming an organization installed the bundle for
  every one; it is now refused (422). Add `--tenant-id acme` to
  `motet deploy dir-deploy`, `git-deploy` or `motet bundle hot-deploy`, or
  `--tenant-id '*'` for every organization (`targeting.tenant_ids` in the
  API). The answer names them as `installed_for`. An organization's own
  admin and service accounts change nothing. In Manage, **Deploy (git)**,
  **Upload** and **Undeploy** act for the organization in the header scope,
  and the button says which; they acted for every organization before.
- **Manage lists every organization's bundles.** With **All organizations**
  selected, **Bundles** showed only the operator's; it now shows each
  organization's, with an Organization column, and **Undeploy** removes the
  bundle from that row's organization instead of from every one. The API is
  `GET /api/v1/deploy?tenant_id=__all__`, for a platform admin.
- **`motet local up` builds the sample MCP servers.** It used to report them
  as not published on a new clone, because their images come only from
  source. The first run takes a few minutes longer.

### Fixed

- **Publishing into a sleeping organization's registry works.** A platform
  admin's publish, validate, skills import or withdraw that named an
  organization in `--publisher` failed with "Valkey is asleep" (500) when
  that organization had been quiet for a few minutes; it now wakes it. The
  same went for an organization's own `validate`. Installing a package
  whose publisher sleeps works too, and leaves the publisher asleep.
- **The first request after moving an organization to another host no longer
  waits for a download.** The new host fetches the organization's data store
  before the move finishes; the first request used to wait for that and
  could fail with "did not wake within 30 s". `motet seats move` takes that
  much longer.
- **Withdrawing a version removes every unused copy's file.** An
  organization that was asleep kept the file of its unused copy, though
  `motet deploy withdraw` listed it under "copies removed". It is now woken
  for the removal. One that does not wake keeps its copy and is named as
  such (`copies_kept` in the API); the version cannot be installed either way.
- **A platform admin's look at a sleeping organization's bundles says it is
  asleep.** The bundle, package, namespace, status and history reads
  answered 500; they answer 409 with the command that wakes it
  (`motet seats ensure <organization>`). Looking still never wakes it.
- **A chat with no model key says so.** It answered "The agent could not
  complete this turn"; the message now names the provider's key that is
  missing and where an admin adds it, with the code `model_key_needed`.
- `.env.example` lists the settings the local stack reads. It named
  `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `GOOGLE_API_KEY`, which nothing
  reads; the names are `MOTET_ANTHROPIC_API_KEY`, `MOTET_OPENAI_API_KEY`,
  `MOTET_GEMINI_API_KEY` and so on. The README names the key the default
  model needs.
- A chat request without a `conversation_id` no longer logs an error for a
  turn that was never meant to be stored.

## [0.7.0] - 2026-12-28

**Upgrading from 0.6.0: check your `.env` first.** One copied from
`.env.example` names a placeholder vault key and salt that now take effect:
remove both lines. With the key, credentials your stack stored no longer open;
the API and the platform worker refuse the salt (see Security).

### Added

- **What each of your app's users cost, and service accounts that do one
  job.** `GET /api/v1/cost/people` answers each person's cost, model calls
  and tokens over a range of UTC days (`from`, `to`, 31 days at most), for
  one identity provider's people (`provider`), one person (`principal_id`)
  or everyone, a page at a time. `motet cost people` and `getPeopleCost` in
  `@motet/client` call it. A service account can now be created with the
  scope `cost` (`motet service-account create --scope cost`), which reaches
  the cost reads and nothing else, or `erase` (with `--roles tenant-admin`),
  which reaches only `POST /api/v1/privacy/people/{id}/delete-all`. An
  app's backend no longer needs an admin's full credential to erase a user
  who closed their account.
- **App sign-ins in Manage.** An organization's admin adds, edits, disables
  and deletes the sign-ins of its own applications (identity providers) on
  **Organization › App sign-ins**, instead of only with
  `motet identity-providers` and the API. **People** on a sign-in's row lists
  the people it has signed in, most recently seen first, with Sign out,
  Disable and Enable for each. The list is also
  `motet identity-providers people <id>` and
  `GET /api/v1/identity-providers/{provider_id}/people` (`limit`, `cursor`).
  These people are still not on Organization › People.
- **Connect your computer in one command.** `motet device connect` signs you
  in if needed, asks what to share, registers the machine and starts it. Run
  it again to change what is shared or to start a stopped device.
- **A device can start when you log in.** `motet device start --at-login`
  (or `motet device connect --at-login`) starts the device at each login and
  again if it ends any way but a stop, on macOS and Linux. `motet device
  stop` and `motet device revoke` turn that off.
- **`motet device status` says whether the device is connected.** It shows
  connected, connecting, or the last error (a certificate it cannot verify, a
  relay it cannot reach) instead of only "running". `motet device start`
  waits a few seconds and says the same; `status --json` has `link` and
  `at_login`.
- **Chat Explorer shows whether your device is connected.** A laptop icon
  in the header has a green dot while one of your devices is connected, lists
  your devices and what each shares, and gives the command to connect one.
  `GET /api/v1/devices` now returns `connected` and `tools` for each device,
  and `@motet/client` has `listMyDevices`.
- **Manage links back to chat.** The account menu in Manage has a **Chat**
  item that opens Chat Explorer in the same organization.
- **The sign-in page links to the documentation, and a stack has a page for
  AI agents.** The sign-in page of Chat Explorer and Manage has a **Docs**
  link and names `/llms.txt`. `GET /llms.txt` needs no sign-in: it is a short
  Markdown page that says what answers at the address, where the documentation
  is and how a program signs in. `GET /help` redirects to the documentation.
  Both point at `https://docs.motet.dev`; set `MOTET_DOCS_URL` to point them
  at your own copy.

### Changed

- **The license files are a release's only terms.** The public repository also
  carried terms written for private evaluation access, which called the source
  confidential, limited it to evaluation, and barred publishing benchmarks and
  using it with AI models. They are gone from it, and `PUBLIC_RELEASE.md` and
  `AGENTS.md` now point to `LICENSE`. The licenses themselves did not change.
- **`motet device configure` applies at once.** A running device restarts
  with the change, which ends the calls it is running; before, you had to
  stop and start it yourself. Pass `--no-restart` to keep the old behaviour.
- **An agent can read and edit files while another agent's command runs in the
  same workspace.** Sub-agents and background calls share their chat's
  workspace. File and process requests no longer wait behind another agent's
  command, or behind another agent's `read` that waits for a process's output;
  commands still run one at a time. A command can therefore list, and
  save as an output, a file another agent wrote while it ran. A workspace that
  was already running behaves as before until it restarts.
- **A command whose tool call has run out of time does not run.** One still
  waiting its turn is answered "not started"; one still running is stopped, up
  to 2 seconds before the call's limit. Before, both could go on after the
  agent was told the call had timed out. For long work use `core.code_process`
  or `core.skill_process`.
- **A sub-agent asked for more has its earlier tool results in full.** A
  follow-up no longer runs tools again for what its reply left out. When its
  history does not fit, the oldest large results become short notes that name
  the saved copy, and long texts it sent to tools are cut to their start, before
  any turn is dropped. A run that stopped without an answer leaves what it read
  too. It costs more tokens on every
  follow-up, and the sub-agent's conversation is much larger: it keeps the
  pages, mail and files its tools read until the conversation is deleted. Those
  results are not refreshed. A sub-agent's instructions now say to call the tool
  again before stating something that can change, but a small model may still
  answer from the old result.
- **Agents are told to run long commands as managed processes.** A command that
  may take more than 5 minutes, or more than 30 seconds while sub-agents work in
  the same workspace, goes to `core.code_process` or `core.skill_process`, so it
  is not stopped at the call's limit and other agents' commands do not wait for
  it. The agent waits for such a command with one call: `read` with the new
  `until_exit: true` answers when the process has ended, or after
  `wait_seconds` (up to 240), and a read of an ended process says, in
  `files_note`, that its files reach the person only when a shell call names
  them in `output_paths`. A sub-agent given `core.code_shell` now gets
  `core.code_process` with it, and one given `core.skill_shell` gets
  `core.skill_process`. An agent of yours with its own prompt reads all of this
  in the tools' descriptions.

### Fixed

- **A service account whose creation failed is no longer left active.** When
  `POST /api/v1/service-accounts` (`motet service-account create`) failed
  after the account was recorded, for example while the stack's Valkey took
  no writes, the call answered 500 and returned no token, but the account
  stayed in the list as active with a token nobody held. The account is now
  revoked when its creation fails. Accounts left this way by an earlier
  failure are still listed: revoke them with `motet service-account revoke`.
- **A device connects to a local stack that is over a year old.** The local
  device relay's certificate lasts a year and was never made again, and its CA
  was one Python 3.13 and later refuse, so `motet device start` logged
  `CERTIFICATE_VERIFY_FAILED` and no device tool worked. `motet local up` and
  `motet local recreate` now make the certificate again when it has expired, is
  within 7 days of expiring or would be refused, and say so. After that,
  restart the relay (`motet local restart device-relay`) and register each
  device again (`motet device register`).
- **An agent uses your connected device when you ask.** With a device
  connected, a plain request such as "what is on my clipboard?" was often
  answered "I can't reach your device": the agent did not look for the device
  tools. A turn now tells the agent that your device is connected and which
  tools it offers. With none connected, the agent looks for a device
  tool before it answers and tells you how to connect your computer, instead
  of saying it has no such tool.
- **The API stops within about 3 seconds, however many chats are open.** It
  served nothing new while it stopped, and with one chat stream open it waited
  until Docker killed it after 10 seconds, on every restart. Requests under way
  now get 3 seconds, then streams are closed; Chat Explorer and `@motet/client`
  pick a reply up again by themselves.
- **An update no longer cuts off work that is still running.** Replacing a seat
  ended a workspace's running shell command at once, and failed any other step
  that needed more than 60 seconds, such as a long model reply. Running steps now
  get up to 5 minutes. A workspace command can still be ended if its organization
  is never idle for those 5 minutes.
- In a later message of a chat, the agent can again ask a sub-agent for more.
  Its history kept only the start of the `core.spawn_agents` result, which
  usually cut off the sub-agent's id. After a wait for an approval, it now also
  has the sub-agents' results in place of the wait.
- With a Gemini model, an agent's history no longer loses earlier tool calls. A
  call in a later step replaced the record of one made before it.
- **A microVM workspace or tenant Valkey that is stopped no longer loses what
  was written just before.** A stop that keeps the volume and not the memory
  now has the machine write its disk first, and goes on after 30 seconds if the
  machine does not answer. A tenant Valkey's clients are held while it stops.
- **On Docker, a request with other credentials no longer changes what a running
  command can reach.** A workspace whose traffic goes through its gate took a
  request's credentials as it arrived, so a command already running could lose
  or gain access. They now apply when the request's turn comes.
- A managed process started with `restart: on_wake` comes back when its microVM
  workspace starts again without its memory, also when the process was too busy
  to be paused as the workspace was put away. It was recorded as exited and
  stayed down.
- In a later message of a chat, the agent
  is told when an earlier tool result was cut to a preview, and how to read the
  rest: with `core.artifact_read` when a copy was saved (the agent is now offered
  that tool), otherwise by running the tool again. A result of 200 characters or
  fewer is kept whole.
- **A new workspace no longer starts late because another one is asleep.** On
  microVM hosts, while one of an organization's workspaces slept with a process
  kept, each new workspace of that organization first looked for the sleeping
  one's saved memory and could start a second or more later, and ten started
  together several seconds later. It never got the other workspace's files or
  memory.

### Security

- **The local stack's ports listen on your machine only.** `motet local up`
  published Postgres, Valkey, Keycloak and every other port on all of the
  machine's addresses, with passwords anyone can read in the compose file. They
  now listen on `127.0.0.1`. If another machine used one of them, put a reverse
  proxy in front, or set `MOTET_BIND_ADDRESS` to the address to publish on: it
  applies to every port, the databases included, so keep a firewall in front.
  With Firecracker seats the ports are still published on every address, since
  the seats need them. If you run `docker compose` yourself on Docker Engine on
  Linux, set `MOTET_PREVIEW_RELAY_BIND_ADDRESS` to Docker's bridge address
  (usually `172.17.0.1`) for workspace previews; `motet local up` does it for
  you.
- **You can set the local stack's vault master key.** The compose file had one
  fixed, public key and ignored `MOTET_VAULT_MASTER_KEY`. It now takes yours
  from the shell or `.env`; make one with `openssl rand -hex 32` before the
  first `motet local up`, and keep it. With none set it still uses the public
  development key. **Before you upgrade, check your `.env`:** one copied from
  `.env.example` names a placeholder key that now takes effect, and
  credentials your stack already stored no longer open under it. Remove that
  line to keep them. Remove its `MOTET_VAULT_SALT` placeholder too: it is not
  hexadecimal, and the API and the platform worker now refuse it.
- **The local stack uses one vault salt.** Only the service that seeds the vault
  read `MOTET_VAULT_SALT` from `.env`, so with a salt set it sealed credentials
  the other services could not open. Every service that opens the vault now gets
  it. If you had set a salt, credentials stored through the API or Manage were
  sealed without it: remove the setting to keep them, or enter them again.
- **A microVM no longer reaches the other services of the host it runs on.**
  A workspace, bundle or MCP server microVM could connect to ports on its own
  host's public address, among them the image registry, which asked for no
  password. It now reaches only what its kind needs, and the web and preview
  ports that the internet reaches. `100.64.0.0/10` is denied like the private
  ranges. If your code reached a service of your own on the host or in that
  range, name it in `MOTET_FC_EGRESS_ALLOW_<ROLE>`. The image registry now
  answers on the host's loopback only.
- **A command in a microVM workspace can no longer read the workspace's link
  secret.** The host served its own record of the workspace to anything inside
  it. It now serves only the three files the microVM reads.
- **A command in a microVM workspace cannot change what the workspace's server
  runs or writes.** The managed processes' logs and records under
  `/scratch/.motet/processes/` are read-only to commands: they can still read
  the logs, and cannot write, delete or replace anything there. The agent's file
  tools do not write there either, and no file request or working directory is
  followed through a link out of `/scratch`: a working directory that is such a
  link is now refused. In a Docker workspace the container is the boundary.
- **A command in a workspace cannot leave a shell startup file that runs in
  later commands.** `core.code_shell`, `core.skill_shell` and the process tools
  run `bash --norc -c` in place of `bash -lc`, so no `.bash_profile`,
  `.bash_login`, `.profile`, `.bash_logout` or `.bashrc` under `/scratch` is
  read. A command that needs a variable or a `PATH` entry sets it itself.
  `/etc/profile` and `/etc/profile.d` are not read either: an image that sets
  variables only there names them in `ENV`. A managed process started with
  `restart: on_wake` before this version keeps its old command until you stop it
  and start it again. Settings a program reads from `/scratch` (`.gitconfig`,
  `pip.conf`, `.npmrc` and the like) still apply to later commands.

## [0.6.0] - 2026-12-24

**Upgrading from 0.5.0: start a new stack on empty volumes.** Credentials that
0.5.0 stored are not read, and neither is what an organization's key encrypted
(see Changed). If your settings name a model listed under Removed, change it
first.

### Added

- **Model endpoints: your own model servers and gateways.** Anything that
  answers Chat Completions or Responses (Ollama, llama.cpp's server, vLLM,
  LiteLLM, a hosted service) can be added with its address, sign-in and models,
  and picked like any other model. An organization's admin adds its own on a
  public `https` address in Manage › Credentials › Model keys, with
  `motet model-endpoints`, or through `/api/v1/model-endpoints`. Whoever runs
  the install adds them for everyone in `config/model_endpoints.yaml`
  (`MOTET_MODEL_ENDPOINTS_FILE`), and may list private ranges with
  `MOTET_MODEL_ENDPOINT_PRIVATE_RANGES`.
  `motet providers policy set --own-endpoints off` stops organizations adding
  their own.
- **New models:** `claude-fable-5-2`, `claude-opus-5-6`, `claude-sonnet-5-6`,
  `gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gemini-4-carbon`,
  `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-helium`, `gemini-3.8-flash`,
  `gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`,
  `muse-spark-1.3`, `grok-4.7`, `kimi-k3.1-pro` and
  `kimi-k3.1-pro-highspeed`.
- **Approval cards in your own React app.** `@motet/react` has `useApprovals`:
  what waits for the person, what it will do, `decide`, and the rest of the
  turn shown after a decision. `useChat` gains `load`, `followResumed`,
  `startedFrom` and `started`; `@motet/client` gains `ApprovalWatcher` and
  `approvalLine`.
- **Start a new chat from a conversation.** Ask to discuss or do something in
  a new chat and the agent shows a card with a brief (`core.start_conversation`);
  your click creates the chat, with a link back to the original, which the
  agent there can search. API clients get a `conversation_offer` frame and
  create the chat with `POST /api/v1/conversations/{id}/start`;
  `@motet/client` has `startConversationFrom`.
- **Short names for sub-agent chats.** A `core.spawn_agents` task takes a
  `title`, so sub-agents given similar instructions can be told apart in the
  chat list.
- **Search one conversation.** `core.conversation_search` and
  `motet.conversations.search` take `conversation_id`: the best exchanges of
  that conversation come back with the text of both sides.
- **Message the agent while it works.** A message sent during a turn joins
  it: the agent reads the message before its next step and answers in the
  same reply. In Chat Explorer, Enter joins the running turn, and
  Cmd/Ctrl+Enter or **Queue** keeps the message for a turn of its own. A
  queued message can be sent now, edited or deleted while it waits; a
  conversation holds up to 10. A turn that is stopped or fails holds the
  queue until the person sends or deletes a message.
- On `POST /api/v1/chat`, `if_running` asks for something else than joining:
  `interrupt`, `refuse` (409 `turn_running`) or `queue` (202). A stream has
  two new frames, `steered` and `steer_taken`.
  `GET /api/v1/conversations/{id}` lists the caller's queued messages, and
  `PUT`, `DELETE` and `POST .../queue/{message_id}/send` act on one.
  `@motet/client` and `@motet/react` do the same.
- **Steer a sub-agent.** A message sent in a running sub-agent's chat joins
  that sub-agent's work, and the agent that started it is told what you said.
- **Work in the background.** With `wait: false`, `core.spawn_agents` and
  `core.tool_call` return at once and the agent goes on; it reads each result
  when it is ready, and its turn stays open until then. An agent can have 8
  sub-agents and 4 tool calls out at once. `core.message_agent` lets it tell
  a running sub-agent something. Stopping the turn stops this work.
- **Follow up with a sub-agent.** With `core.ask_agent`, an agent gives a
  finished sub-agent of its conversation more work instead of starting a new
  one. The sub-agent keeps its task, earlier replies and tool calls, with
  short previews of their results, and a turn can ask at most 8 times.
- **Ask another chat.** Mention one of your chats with @ in Chat Explorer and
  the agent can ask that chat's agent a question, or to do something there,
  with `core.ask_agent`; the work stays in that chat. For a chat you did not
  mention, it shows you the chat and the exact message and waits for your yes.
  API clients send `mentions` with `POST /api/v1/chat`, and `@motet/client`
  takes `send(text, { mentions })`.
- **Sign a person out everywhere.** `motet grants sign-out` and
  `POST /api/v1/grants/principals/{id}/sign-out` refuse every token the
  organization was given for a person before now, and end their browser and
  CLI sign-ins, which signs them out of their other organizations too. The
  person stays enabled and can sign in again. An organization's admin can
  run it.
- **Rotate an organization's key.** `motet tenants rotate-key` and
  `POST /api/v1/tenants/{id}/key/rotate` make a new encryption key. The
  replaced key is kept, so everything stored stays readable and nothing goes
  offline. `--emergency` also moves the organization's search and workspace
  authority to the new key: the organization is offline meanwhile, and its
  workspaces keep their files while running programs stop. Neither kind
  encrypts stored conversations, files and credentials again: the new key
  protects what is written after it. It needs the platform role, and the
  reason goes on the organization's Audit record.
- **Approved work shows live.** After a person approves a call, Chat Explorer
  streams the rest of the reply as it is written. `@motet/client` has
  `ChatTurns.follow` for the same in your own app.
- An agent that uses a person's GitHub sign-in is told which accounts the
  GitHub App is installed on and whether it has all their repositories, with
  the link to add more. GitHub leaves out what the app cannot see, so a short
  list looked complete.
- `core.artifact_view` takes `show`, which puts the person's own image or
  video under the reply.
- `pip install motet-ai` installs the SDK and the `motet` command.
- An organization's admin has **Manage** in Chat Explorer's account menu.

### Changed

- Installing from a checkout (`uv sync`) now needs a C compiler: the Xcode
  Command Line Tools on macOS, or `build-essential` on Debian and Ubuntu.
- The default Gemini model is `gemini-3.5-flash-lite` (was `gemini-2.5-flash`).
- The default OpenAI model is `gpt-6-luna` (was `gpt-4o-mini`, which OpenAI
  shuts down on 2027-01-14). If your settings name `MOTET_OPENAI_MODEL_NAME`,
  change it there.
- Opening an install's bare address in a browser now goes to Chat Explorer
  (`/chat`). Other clients still get the API's name and version from `GET /`.
- Under Activity in Chat Explorer, hovering a tool's line (for example
  "Listing schedules") shows the tool's name
  (`core.scheduled_commands_list`).
- The model list in Chat Explorer holds only models you can pick. One whose
  provider has no API key is left out (it was greyed out), and so is the mock test
  model, which a request can still name. `GET /api/v1/models` says which with
  `available`.
- **Approval cards say what will happen.** A request to schedule a task, or to
  save or share a workflow, leads with a plain description (what runs, when,
  how often, when it stops). Any other tool reads as "Run “send gmail message”
  from google_workspace" with every argument shown whole; a scheduled prompt
  and every step of a workflow are shown whole too. The tool and its raw
  arguments are under **Details**, in Chat Explorer and in Manage's review
  (where an approver opens Details to edit them).
  `GET /api/v1/approvals/{id}` gives it as `calls[].summary`, and
  `@motet/client` has `summaryLineText`. `callsOf` no longer cuts long values.
- **Schedules say how often in words.** Chat Explorer's Automations and
  Manage's Schedules read "Weekdays at 9:00 AM (UTC time)" where they showed
  the cron expression (Manage keeps it underneath). Each schedule in
  `GET /api/v1/schedules` has it as `repeats`.
- `core.spawn_agents` takes a single task, waited for or not, so asking for
  one sub-agent works. A waiting call needed at least two and answered with an
  error.
- **A conversation keeps one agent.** `POST /api/v1/chat` answers `400` to a
  request that names another agent than the conversation's. Start a new
  conversation to use it.
- **One turn at a time runs in a conversation.** A second chat request used to
  start a turn beside the first. It now joins the running turn, unless
  `if_running` says otherwise. A request for a different kind of turn (client
  tools, an output contract, a prefilled call, Continue, another agent or
  surface) answers 409 `turn_running`, and so does the OpenAI-compatible
  endpoint for any request. A schedule or a bundle's `motet.agents.turn` waits
  its turn.
- **Disabling or removing a person takes effect at the API within 5 seconds**,
  whichever way they signed in; a service account is checked too. Before, the
  person could go on reading their own conversations and files until their
  token expired. A token issued before they were enabled again stays refused.
  A stream that is already open is not cut off. An admin can no longer
  disable themselves.
- `core.http_get_browser` returns the whole page's text, menus and footer
  included, not the block the page marks as its main one.
- **Stored credentials are bound to their owner.** Each is sealed with
  AES-256-GCM together with its organization, name and access settings, so a
  copy placed in another organization's record, or a record whose access was
  edited in the database, does not open. Credentials stored by 0.5.0 or
  earlier are not read, and neither is what their organization's key
  encrypted: start a new stack on empty volumes.
- `vault-init` has no built-in master key and exits when
  `MOTET_VAULT_MASTER_KEY` is not set.
- `git`, `docker` and `cosign`, which the platform worker runs to build
  bundles, start without Motet's settings and secrets.
- **Each core command says who can use it.** A core command has one of
  three levels: `members` (the API's execute route, a schedule, and
  everything an author writes), `authors` (only inside a workflow step, an
  agent's turn hook or a bundle's code) or `internal` (only Motet itself
  runs it). `GET /api/v1/commands`, Manage's Commands page and
  `motet command list` show each command's level as `open_to`. Who may run
  what through the execute route or a schedule is as it was. A bundle's own
  commands are open, as before.
- A workflow step, a turn hook and a bundle's code can no longer name an
  internal command, such as `core.gather`, `core.map` or a seat or tenant
  command. The call is refused, and publishing a bundle that names one
  fails with the command's name. In a bundle, use `motet.join` and
  `motet.apply` for parallel work; a workflow runs a list one item at a
  time.
- A workflow step's `execution_context` takes `timeout_seconds` and nothing
  else. A step can no longer choose or avoid a worker or set `max_retries`
  or `metadata`; any other key is an error.
- Only an organization's admin changes its model profile or lists the
  organization's workspaces.
- **Paused workflow runs are listed per person.**
  `GET /api/v1/workflows/runs`, `motet workflows runs list` and
  `core.workflow_runs_list` give the caller's own paused runs; they gave
  every person's in the project. An organization's admin still gets every
  person's from the API and the CLI, and can now read, watch, pause and
  cancel any of them. Only the person a run belongs to resumes it.
- **An agent's oversight settings follow the agent whose turn is running.**
  The tool rules, checks, provider-tool setting, approvers and action record
  an admin sets for one agent apply to everything that agent's turn starts:
  its tool calls, its sub-agents and the workflows it runs, their
  `core.agent_loop` steps included. An agent it calls works under its own
  settings. Before, a `core.agent_loop` step, a bundle's `metadata=` on a
  call or a schedule's context could name the agent the settings were read
  by, and a loop step that named none ran under the organization's general
  settings even inside a stricter agent's turn. `agent_id` on a loop step
  and in command metadata is now a label only. To run under an agent's
  settings, run that agent (`core.agent_turn`, `motet.agents.turn`). A
  workflow that no agent's turn started is held to the project's and the
  organization's settings.
- **Unused bundle images are removed.** The local stack's image registry kept
  every image a publish built. A daily job now removes the ones no bundle or
  MCP server version has used for 7 days. A publish that comes while it runs
  waits for it, about a minute on a small stack. A registry of your own
  (`MOTET_DEPLOYER_BUILD_REGISTRY`) is left alone.

### Removed

- Motet no longer runs local models itself: the `local-inference` service, the
  `local` provider with its models, the `MOTET_LOCAL_*` model settings,
  `GET /api/v1/workers/managers/status`, `motet workers managers` and Manage's
  Local inference page are gone. Run a model with Ollama, llama.cpp's server,
  vLLM or a gateway and add it as a model endpoint.
- `gemini-2.5-flash`, `gemini-2.5-pro` and `gemini-3.1-flash-lite-preview`,
  which Google has shut down. Use `gemini-3.5-flash-lite` for Flash and
  Flash-Lite and `gemini-3.8-flash` for Pro, and change
  `MOTET_GEMINI_MODEL_NAME` if your settings name one of them.
- `claude-sonnet-4-5-20250929` and its alias `claude-sonnet-4.5`, which
  Anthropic retired on 2026-11-30. Pin `claude-sonnet-5-6` instead.
- The `master_key` vault mode (`MOTET_FC_GUEST_VAULT_MODE`,
  `MOTET_DOCKER_SEAT_VAULT_MODE`). Every seat reads the vault with a lease of
  its own, and none can be given the platform's master key.
- **A command's `priority`.** It never ordered work. It is gone from
  `@motet.command`, from `motet.do`, `join`, `apply`, `maybe` and
  `dispatch`, from `motet.commands.run` and `motet.schedules.create`, from
  the schedule API's request and rows, and from `motet schedules create`
  (`--priority`). An installed bundle that passes `priority` to one of
  those calls is refused at that call. One that only sets it on
  `@motet.command` keeps working until it is published again, and that
  publish fails. In both cases remove it and publish the bundle again. The
  Python and TypeScript SDKs are 0.6.0 for this.
- A schedule's worker options: `target_worker_id`, `preferred_worker_ids`,
  `worker_affinity` and `avoid_worker_ids`. Motet picks the worker a
  schedule's command runs on.

### Fixed

- An `output_contract` with a `json_schema` and no `format` now asks the model
  for JSON in that shape, and the reply is checked against it. The schema was
  ignored before, so a turn that answered in free text can now fail if the
  model does not return that shape. An agent in a bundle published earlier
  keeps answering in free text until you publish the bundle again.
- Built-in web search works again on DeepSeek Flash, which had stopped
  searching and returned no sources.
- DeepSeek models no longer reason when thinking is off (calls with built-in
  web search still reason a little), and `low` effort is sent as `low`.
- DeepSeek's reasoning now shows when thinking is on.
- Gemini 3 and later think at their lowest level when thinking is off, and
  follow the effort setting when it is on. They used to run at their own
  default, which could use up a short reply's whole output limit.
- Spend on `deepseek-v4-pro` is counted at its own price, not the much lower
  Flash price, and on `grok-4.5` cached input at $0.30 per million tokens.
  `grok-4.5`'s context window is 500,000 tokens, not 1,000,000.
- A conversation whose turn waits for your approval shows your message, what
  the agent wrote before it asked, and the steps it had taken (under Activity),
  after a reload. It showed only the approval card until the turn had gone on.
- A small model reads saved instructions and recalled facts apart from what you
  wrote. Both reached it as one message, so it could reply to your saved
  instructions, or ask whether to do what you had just asked for. Your words are
  now marked `<user_message>` in the model's request.
- A reloaded conversation shows what the agent wrote before using a tool, as
  it did while the reply streamed. It showed only the text after the last tool
  call.
- A turn that waited for an approval keeps its tool calls in the conversation,
  the approved ones included. A reload shows them, and later turns know they
  ran, so an agent no longer repeats an action it had already taken.
- A sub-agent's conversation keeps the tool calls it made, so a later message
  there sees them.
- `POST /api/v1/schedules` creates a schedule with or without the trailing
  slash. Without it the route answered 405.
- A command running in a workspace no longer holds up every other turn on the
  same worker.
- An approved call runs when its tool fills in default values. It was refused
  because its arguments no longer matched what the person had approved.
- An agent goes on after a person approves its sub-agent's call. The
  sub-agent finished and the agent's own turn never resumed.
- Chat Explorer shows the reply that follows an approval without the chat
  being opened again.
- A saved workflow runs right after it is saved, shared or changed. A worker
  that had not loaded it answered "unknown workflow".
- A screenshot or image a workflow makes shows under the reply.
- An agent is told why a tool could not run (its MCP server is off, is not
  installed or does not offer the tool). It saw an empty error and tried
  again.
- `core.http_get_browser` gives the agent the links, images and script result
  it asked for. They were collected and left out.
- An MCP server that uses a public multi-platform image is recorded under the
  name the stack's registry holds, so the image can be pulled again. Publish
  the server from its source again to correct one already installed.
- An organization created on a running stack has long-term memory at once.
  It had none until the platform worker restarted.
- One organization whose Valkey does not answer no longer holds up the
  others.
- A new chat stays open when Chat Explorer's list loads. The page could jump
  to an older chat, and the next message went there. The page's address
  follows the open chat.
- Text an agent writes before and after a tool call no longer runs together
  while it streams.
- A turn that paused and resumed is one row in Manage's Tasks list. Its
  earlier parts stayed listed as suspended.

## [0.5.0] - 2026-12-15

The snapshot after 0.2.3: each organization runs on seats of its own
(workers, MCP servers, workspaces, bundles and its Valkey) on Firecracker
or Docker hosts, with tenant isolation from routing through Valkey to the
vault. The license files name Cantina Consulting, Inc. as the licensor.

**Coming from 0.2.x:** there is no upgrade path, and data is not carried
over. 0.5.0 does not read the keys and records an earlier version stored
(conversations, memories, bundles, credentials, schedules), so start a new
stack on empty volumes. Settings
read their `MOTET_` names only, and a bundle for an earlier version is
updated and published again (see Changed and Removed).

### Highlights

For people building agents:

- **TypeScript bundles.** A bundle's commands, tools and event handlers can
  be written in TypeScript with `@motet/sdk`; `npm create motet-bundle`
  scaffolds one. TypeScript is for `tools` bundles; agents and workflows
  stay YAML.
- **Agents in your own app.** `@motet/client` and `@motet/react` (Apache
  2.0) stream a chat into your own pages. Your app keeps its sign-in: an
  admin adds it to the organization as an identity provider, and each of
  your users has their own conversations, memory, files and accounts.
- **Workspaces.** Code an agent runs has a computer of its own, apart from
  the platform's data and credentials: files that stay between calls,
  long-running processes, and a preview address for a server it started. A
  person can keep one and attach it to several conversations.
- **Skills from elsewhere.** `motet bundle init --type skills --from` turns
  Agent Skills folders in a git repository, a zip or a folder into a bundle.
- **Events and webhooks.** `@motet.on` runs a bundle's function when an
  event happens, and GitHub, Stripe or any signed webhook can be the source.
- **Conversation search.** An agent or a bundle finds what was said in the
  person's own past conversations, by meaning and by keyword.

For people using agents:

- **The Lockbox.** Each person's sign-ins and tokens, and the
  organization's, in one place that says what may use each one. No route
  returns a stored value.
- **Your own machine as a device.** `motet-device` lets a person's agents
  use the folders, programs and clipboard they chose to share, with each
  program in an OS sandbox.

For an organization's admins, in Manage and from the command line:

- **People and projects.** Invite people by email, give them roles, and
  split work into projects that keep their data apart. One sign-in serves
  every organization a person belongs to.
- **Tool policy and approvals.** Allow a tool, deny it, or hold it for a
  person's yes, per project and per agent.
- **MCP servers without code.** Add one from the gallery, a URL, an image or
  a package, review every tool it offers, and turn on the ones you want.
- **Your own model keys, and budgets.** Use your organization's provider
  keys, see cost by person, and set daily and monthly limits.
- **Privacy and oversight.** Admins open a person's private data only inside
  a case or with a reason, and each read is recorded; an organization can
  turn that access off. An optional action record keeps what agents did for
  the reviewers you assign.

### Added
- Conversation history fitted to each model: a turn's token estimate is
  calibrated against the provider's reported prompt tokens for the same
  model; inside a turn, the prompt is held under 80% of the model's context
  window or its first price step by clearing the turn's older tool outputs
  to stubs that name their stored artifact (`core.artifact_read`), then
  cutting past turns; a provider's "prompt is too long" refusal
  (`provider_prompt_too_long`) is retried once with the prompt fitted to
  the window it named. The organization's history size and ceiling are
  memory-policy fields (`history_tokens`, `history_tokens_max`), set in
  Manage › Cost › Budgets, where a project, an agent, or an agent in one
  project can be given its own. Every hosted tool-use model records its context
  window; a local model's is its `n_ctx`. A cleared output with no stored
  copy is saved as it is cleared; a sensitive tool's output is cleared only
  when the provider refuses the prompt. A stub says several stored outputs
  can be read in one step, and the first time a turn's outputs are cleared
  the agent is told once how many are already cleared, to note what it
  needs from each new result as it arrives, and to read back a cleared
  output the task needs before its final answer.
- Long-prompt price steps for gpt-5.4, gpt-5.5, the gpt-5.6 and gpt-6
  families (above 272K), Grok 4.5 and 4.6 (from 200K) and Gemini 3.1 Pro
  (above 200K).
- Platform alerts by email: the `alerts` service on a hosted stack's main
  host mails the operator's fixed list (`MOTET_ALERT_EMAILS`) when an alarm
  counter rises, the `/health` platform line is not ok or has fewer members
  live than run, or the platform Valkey does not answer; each OVH host's
  check mails the same list its problems (`motet-alert`). One message when a
  condition opens, a reminder every 6 hours, one when it clears. A periodic
  job's pass over its interval or its lock is now an alarm
  (`platform_job_over_interval`, `platform_job_over_lock`).
- The local Compose stack enforces user grants (`MOTET_USER_GRANT_MODE`
  defaults to `enforce` on the API, the platform worker and the scheduler;
  set it in `.env` for another mode). A Docker seat is started with its
  tenant's mode and the grant public keys, and a stopped seat whose mode or
  keys changed is minted again instead of started.
- Media seats: video derivation (`core.derive_video_visuals`,
  `core.derive_video_transcript`) runs on a tenant's media seat, built from
  the new `media` image (the worker image plus ffmpeg, and Whisper with
  `MOTET_MEDIA_INSTALL_WHISPER=1`), woken on demand and released with the
  tenant. A tenant runs `media_seats` of them (default 1, capped by
  `MOTET_MAX_MEDIA_SEATS_PER_TENANT`), each running `MOTET_MEDIA_SEAT_JOBS`
  (2) jobs at once. Locally the `media-1` Compose service.
- `python3.14` is the Python bundle runtime, and the default for a bundle
  that names none. A runtime supplies the interpreter only (the platform's
  CPython at `/opt/python/3.14`, on the interpreter-only
  `bundle-base:py3.14-<tag>`); a Python bundle's image carries the SDK of
  the release that built it (packed from that release, never fetched from a
  package index), the SDK's dependencies and the bundle's own requirements
  in `/opt/bundle`, resolved together with hashes, wheels only, audited, with
  an SBOM. The bundle process runs isolated to those packages, so nothing
  the seat's runtime has installed can be imported. A bundle declares only
  what it imports beyond the SDK; a `motet-sdk` line is a range the
  release's SDK must satisfy. A publisher's bundles with the same
  requirement set share one image and packages disk. `worker_build` records
  the image's `runtime`, `sdk` and `python`.
- Every installed hosted bundle is checked on the deployed `bundle-base`
  before a Firecracker host's goldens are cut, the way a seat on the new
  goldens would load it (its files, the new SDK and base packages, its own
  packages after them). A bundle the new SDK would break stops the cut and
  is named with who runs it and the error.
- Request traces (`MOTET_TRACE_ENABLED`) are pruned: a trace older than
  `MOTET_TRACE_RETENTION_HOURS` (24) is removed, and beyond
  `MOTET_TRACE_MAX_TRACES` (5000) the oldest go first.
- A platform admin's change in another tenant (a successful write over
  the API that names it) is an `api.platform_action` row on that tenant's
  audit record, shown in Manage's Audit page tagged "platform".
- Hosted bundles (`MOTET_BUNDLE_HOSTING_ENABLED`): a bundle whose
  `config/exec.yaml` declares `worker_requirements_path` gets a worker
  image built at publish on `worker-base`, with hash-pinned, wheels-only
  resolution against the runtime, a pip-audit gate on fixable HIGH and
  CRITICAL findings and a CycloneDX SBOM. Its commands and tool calls
  route only to its bundle workers (`bundle:<id>`), which take nothing
  else.
- `worker-base`: the slim worker image (the `base` dependency group,
  342 MB) that bundle worker images build on. Its build runs an offline
  boot check (seat preload, stack warm-up, a bundle load), and a unit test
  runs the same check with every package outside `base` blocked.
- Tenant compute domains: each provisioned tenant has its own workers,
  discovery catalog and request budget, and a tenant's
  commands route only to its own workers.
- Firecracker seat hosts: a lifecycle backend and host agent that wake
  worker, MCP server and workspace seats from snapshots in
  seconds, bake guest images from the MCP catalog, publish runtime disks
  through S3, and hibernate idle tenants.
- Docker seats for local tenants: the platform mints, parks, wakes and
  reaps a tenant's seat containers, so a local tenant needs
  no compose edit.
- Vault leases: seats read credentials through `POST /api/v1/vault/resolve`
  with a per-seat lease instead of holding the vault master key, and a
  lease gets only its own tenant's encryption key (plus the shared
  `discovery-tenant` one).
- `motet-valkey-gateway`: the per-host proxy through which seats reach
  Valkey, authenticated by the seat's lease, with a rule table per role
  and `off` / `log` / `enforce` modes. It stamps every command a seat
  dispatches with the seat's tenant, and the receiving worker runs a
  stamped command only under that tenant. The local stack runs it in
  `log` mode.
- Per-tenant routing rosters published by the platform worker; a seat
  never reads the fleet roster.
- Firecracker seats reach Valkey through the Valkey gateway as themselves
  (`MOTET_FC_GUEST_REDIS_GATEWAY_URL`; the Lima lab by default, EC2 with
  `MOTET_SEAT_REDIS_GATEWAY=1` and a `motet-valkey-gateway` unit), and
  their egress policy allows the gateway instead of Valkey.
- A key-family inventory for the Valkey gateway, checked against the rule
  table in the unit suite and through an `enforce`-mode gateway in the
  Docker test stack, and `python -m motet.core.valkey_gateway.inventory`
  to list live keys no family covers.
- A person's machine as a device: `motet-device` runs there and dials the
  stack's device relay over TLS (TCP 6393) with its own token. It answers
  only for the folders, commands and clipboard the person turned on, and
  holds no organization credential.
- User grants (`MOTET_USER_GRANT_MODE`, default `enforce`): with grants on, a
  user's root command gets a 15-minute Ed25519 grant naming the tenant,
  principal and root command; it rides in the encrypted command payload,
  children for the same user inherit it, and it is re-minted before it
  expires. The signing key is a platform vault row no seat or device can
  resolve. Workers, seats and the vault's resolve check the grant (`log`
  counts failures, `enforce` refuses); seats renew through
  `POST /api/v1/grants/exchange`; admins can disable a principal or revoke
  a grant (`/api/v1/grants`). The mode can be set per tenant
  (`motet-cli tenants provision --user-grant-mode`), so enforcement rolls
  out tenant by tenant.
- Seat hosts are observed every 3 s (`MOTET_SEAT_OBSERVE_SECONDS`): a seat
  that dies without retiring leaves routing, and its tenant's roster,
  within seconds.
- Manage filters its inventory lists by the header tenant selector.
- Chat Explorer says how much history the last reply's model was sent,
  beside the reply's cost ("History 24k tokens · 98% cached"). The line
  names the history size only when the history is within a fifth of it or
  the earliest turns were left out; the hover gives what was sent, the
  size and what set it.

### Changed
- Cantina Consulting, Inc. is named as Motet's licensor: in the copyright notice of
  every license file, the commercial and evaluation terms, and the
  documentation's license line. The license terms are the same.
- An agent turn takes up to 100 tool rounds when its agent sets no
  `max_iterations` (it was 20). The turn's cost, prompt-token and tool-time
  limits and the stall check stop a long turn; the round count is a backstop.
- A `core.spawn_agents` child has the default agent's limits (100 rounds, the
  turn cost and prompt-token limits, no tool-time limit) in place of 10 rounds,
  $0.20, 80,000 prompt tokens and 60 seconds of tool time, so a child can carry
  out a coding task. Its brief no longer claims an 8-tool-call limit.
- A tool result is cut once, by the agent loop, on a line boundary, with a
  marker naming what was cut and where to read on; the registry's context
  manager no longer trims results. A result whose JSON is longer than
  `MOTET_TOOL_RESULT_INLINE_MAX_CHARS` (262,144) crosses the command queue
  as a view of its head and tail, with the view's lengths and its artifact's
  id beside it on the response (`result_view`), never inside the tool's own
  output; `motet.tools.execute` reads the artifact and returns the whole
  result (an error when the tool's result was not stored). An error result is
  stored and bounded like any other, and a result whose store failed crosses
  whole up to the store's size limit. `core.artifact_read` reads a stored
  tool result at the offsets the marker names, and reads any other tool
  artifact as the file it is.
- `core.http_get` returns an HTML page as its readable text (headings,
  lists, absolute links, tables; `format: raw` keeps the markup), names a
  body that is not text (an Office file and an archive among them) instead
  of decoding it, opens the text with `HTTP <status>` outside 200-299, and
  reads at most `MOTET_HTTP_GET_MAX_BYTES` (5,000,000) of a body, saying
  where it stopped. It follows redirects, up to five a call inside the
  call's timeout: each address is checked against the domain lists, a
  redirect to another host is followed only when that host resolves to
  public addresses, and `url` names the address the body came from. A
  redirect that is not followed comes back as the redirect, its `Location:`
  line saying why.
- `core.http_get`, `core.http_post` and `core.http_get_browser` fetch
  public addresses only: an address that resolves to a private, loopback
  or link-local address is refused before anything is sent, and
  `core.http_get` and `core.http_post` connect to the addresses that were
  checked. `core.http_get_browser` holds every request its page makes to
  the same rule (a redirect, an image, a script's fetch, a WebSocket) and
  reports `blocked_requests` and `blocked_navigation`. A stack whose agents
  fetch its own services sets `MOTET_HTTP_TOOL_ALLOW_PRIVATE=true`.
- `core.agents_list`, `core.workflows_list` and
  `core.scheduled_commands_list` return `next_offset` when another page
  follows; an agents or workflows page stops before the result would be
  clipped.
- The default agent, the subagent and `core.agentic_loop` list up to 12
  tools directly (`max_tools`), up from 8 and 10.
- `core.http_post` reads at most 1,000,000 bytes of a response body, shows
  the first 5,000 characters, and sets `truncated` when either left part of
  the body out.
- `core.http_get_browser` returns a page's whole extract (up to 5,000,000
  characters, a memory bound) in place of its first 80,000 characters; the
  agent loop shows its start and where to read on.
- A turn's prompt-token rail (`MOTET_AGENT_MAX_PROMPT_TOKENS`, prompt
  tokens not read from the provider's cache) defaults to 500,000, up from
  200,000: a long tool-heavy turn that clears older outputs writes the
  cache again and stopped short of its work. The $0.75 dollar rail still
  applies.
- The stack's mail settings are `MOTET_SMTP_*` (were `MOTET_KEYCLOAK_SMTP_*`):
  Keycloak's invitations and the alerts share them. Rename them in an env's
  file and in a running stack's `.env`.
- The CLI command is `motet`. `motet-cli` stays installed as the same command (in `motet-sdk` and `@motet/cli` too), so scripts that call it keep working; help, version output, error text and the docs say `motet`.
- The device tools name the person's device. `core.host_exec` is
  `core.device_shell` and takes a shell command string (`command`, run with
  `bash -c`, not a login shell) in place of `argv`; `core.file_*` is
  `core.device_file_*`, and the clipboard and process tools are
  `core.device_clipboard_read`, `core.device_clipboard_write` and
  `core.device_process_control`. The `device_v1` link is interface version
  2: the broker refuses a device on another version with the cause, so
  every device updates `motet-device`. A bundle that calls the old names or
  passes `argv` breaks until it is updated; app-builder 0.4.0 is.
  The device and the workspace seat run commands through one runner,
  `motet_sdk.process.runner.run_call`: a background child that keeps a
  command's output no longer holds the call open until its timeout.
- Every exec call runs in a workspace, on Firecracker and Docker alike.
  `core.worker_exec` is `core.code_shell`: a shell command (`bash -lc`)
  in the conversation's workspace on the built-in `code` stack, or a
  fresh workspace for one call (`workspace: fresh`, the default with no
  conversation), with `input_artifacts` and `output_paths`.
  `core.workspace_shell_exec` is `core.skill_shell` (`workspace: skill |
  fresh`), and a skill's commands run from its folder,
  `/scratch/skills/<name>`. A call that names a kept workspace with no
  conversation is refused with the cause. Skill runners run in a fresh
  workspace (`lifetime: ephemeral`) or the skill's (`workspace`), so the
  `skills-demo` runner works on Firecracker. The workspace key drops the
  image stack; Manage's page is Workspaces.
- Routing is by component: every command belongs to one
  (`runtime`, `core`, `core.media`, `core.device`, `platform`, `mcp`,
  `bundle:<id>`; `motet/core/workers/components.py`), a worker row says
  which components it serves and which its image implements
  (`/etc/motet/image-target`), and the router sends unpinned work to a
  worker that serves the command's component and pinned work to one that
  implements it. A routing failure wakes the seat that serves the
  component (Core, media or bundle seat). A worker refuses a command
  whose component its image does not implement. Manage's Seats page
  shows each worker's kind and the components it serves.
- Staff sign in to the `operator` organization, the only one where
  `motet-admin` makes a principal a platform admin; the role is ignored
  everywhere else, `platform` included. `platform` holds the platform's
  own work and no people: the Keycloak bootstrap removes any member it
  finds there, no seat is reserved or leased for it, and its chat turns
  and schedules are refused. The migrator seeds `operator` with `platform`,
  and the platform worker gives it a ready compute domain with user grants
  enforced. The admin agent runs on `operator`'s seat; its `motet_admin.*`
  tools ask the platform with `core.admin_read`, answered only for
  `operator` on a signed grant that carries `motet-admin`, and the
  schedule and cost summaries take an optional `tenant_id`. The API key
  (`X-API-Key`) acts as `api_key` in `operator`. A platform admin's seat
  and tenant lifecycle calls run as `platform`, naming the admin.
- The embedding topology is a setting: `MOTET_EMBEDDING_TOPOLOGY` is
  `sibling` (default) or `in_process`.
- There is no MCP manager process. Each MCP server instance runs in a seat
  of its own, and the worker that calls it starts it and talks to it over
  Valkey streams, so several workers share one instance.
- A deploy is expand, ship, roll, contract. Platform migrations after
  0025 go on an `expand` or a `contract` Alembic branch
  (`motet.core.audit.migrate --phase expand|contract|all`), and a
  stored-data migration names its `phase`. `deploy-app` runs the expand
  phase; seats running the previous build are replaced by the platform's
  roll (`imf.seats.roll`: workers surge then drain, bundle seats drain and
  wake again, no work in flight cut); the contract phase,
  which removes what the previous build read, runs once the roll is done.
  Hosts report running seats on an older build (`bake_stale` on a
  Firecracker `/shelf` seat, `stale_seat_ids` in every observation).
- Conversation surfaces are each organization's. `/api/v1/surfaces`
  lists the caller's organization's catalog (`tenant_id` names another,
  with the platform role): the built-ins, the surfaces its admin
  (`tenant-admin`) creates, edits and deletes, and those its installed
  bundles declare, named `<bundle>.<id>` (`cursor.cursor_ide`) and set
  with each version, removed on uninstall. An agent's surface override
  (`PUT /api/v1/agents/{id}/surfaces`) is the organization's admin's and
  applies in that organization only. Chat and the conversations list
  refuse a surface outside the caller's organization's catalog. Surfaces
  and overrides are kept in Postgres (`catalog.surfaces`,
  `catalog.surface_overrides`) with each change audited; stored-data
  migration `0007_global_surfaces_dropped` deletes the former shared
  keys, and a bundle's surfaces return on its next publish or propagate.
  Manage's Surfaces and Agents pages and `motet-cli surfaces
  --tenant-id` follow the selected organization.
- Settings read their `MOTET_` names only. The platform's provider keys
  are `MOTET_OPENAI_API_KEY`, `MOTET_ANTHROPIC_API_KEY`,
  `MOTET_GEMINI_API_KEY`, `MOTET_XAI_API_KEY`, `MOTET_META_API_KEY`,
  `MOTET_MOONSHOT_API_KEY` and `MOTET_DEEPSEEK_API_KEY`; `OPENAI_API_KEY`,
  `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `MODEL_API_KEY` and the other vendor
  names are no longer read, so a host's own key never becomes the
  platform's. The turn gate flag is `MOTET_TURN_GATE_SKIP_SIMPLE` only.
  The Compose files and deploy templates use the `MOTET_` names; an
  existing `.env` must rename its keys.
- The unit inside a tenant is a **project**: `motet_id` is `project_id`
  everywhere (`motet.project_id`, Pydantic fields, query and body
  parameters, logs). The bundle state, artifact RAG, vault credential and
  MCP `visibility` / `credential_scope` scope named for it is `project`
  (bundle state's default). HTTP sends `X-Project-Id`; the catalog routes
  are `/api/v1/tenants/{id}/projects`, the CLI `motet-cli tenants
  projects` and `motet-cli service-account --project`; the server default
  is `MOTET_PROJECT_ID` and the token claims `MOTET_JWT_PROJECT_CLAIMS`
  (`project_id,project`). The catalog table is `catalog.projects`
  (migration 0019; `catalog.motets` is dropped without copying). Data
  stored under the old names is not read.
- A request that acts inside a project works in one: `X-Project-Id`,
  else its token's project claim, else `default`, chosen after its
  credentials are checked (missing or bad credentials stay 401). The
  project must be active in the caller's tenant, else 404
  `project_not_found`; a service account works only in its stored
  project. Routes that act on the tenant or the platform (sign-in,
  identity, the tenant catalog, seats and other compute, bundle secrets,
  skills, surfaces, event handlers, webhooks, provider keys, models, cost,
  audit, logs, grants) read no project. Every tenant has the project `default`,
  created with the tenant and never deleted. Manage list filters with no
  project named cover every project of the organization. `motet-cli`
  sends `X-Project-Id` with any credential when `MOTET_PROJECT_ID` is set.
- Admin roles: `motet-admin` is the platform role and applies only to a
  principal of the `operator` tenant; `tenant-admin` administers the
  holder's own tenant on every tenant-admin page (packages, vault, budgets,
  provider keys, bundle secrets, user grants and service accounts, beside
  audit, logs, event handlers and webhooks). A role that has no effect where
  it is held is dropped at sign-in and reported by `/api/v1/identity/me`
  (`ignored_roles`), Manage and `motet-cli auth status`. Manage gates pages
  on `is_platform_admin` / `is_tenant_admin` from `/api/v1/identity/me`.
- A person in several organizations signs in once, and each request names
  the one it acts in (`X-Motet-Organization`); without it the request is
  refused (`organization_required`), never given a default.
- Valkey GLIDE is opt-in and in no image (about 54 MB off the
  API, scheduler and worker images). `MOTET_VALKEY_CLIENT=glide` without
  the `glide` dependency group now fails at startup instead of silently
  running on redis-py.
- The API, scheduler, migrator and vault-init images drop leftover
  browser settings, C compilers and packages they never import (the API's
  document readers; the scheduler's Pillow and boto3) and install
  wheels only: API 1.38 GB to 764 MB, scheduler 993 MB to 433 MB, migrator
  941 MB to 420 MB, vault-init 828 MB to 343 MB.
- Every worker type builds from one chain, `docker/images/worker/Dockerfile`:
  `worker-base` → core → `platform` and `worker` → `media`, as
  build targets. Each layer adds only its own packages from the lock, and
  the platform and standard workers share their base and core layers.
  The LLM SDKs and mcp are only in the standard worker (and `media` above
  it); the platform worker no longer carries them.
  The Valkey gateway runs from `worker-base` (342 MB) on every host and
  locally, instead of the platform or standard worker image.
- Every Motet image installs its Python packages from `uv.lock`: one
  dependency group per image, exported to hash-pinned
  `docker/locked/<group>.txt` and installed without resolution. Local and
  CI environments use `uv sync`.
- Schedules are stored under their tenant (`{tenant}:schedules:*`).
  A one-time schedule completes after its run.
- Search indexes (artifacts, memory, discovery catalog) are created by
  the platform, never at worker boot; a tenant's memories use only its
  own index.
- Seats ask the platform worker for wakes, MCP server seats and workspace
  seats under their own tenant, and the platform sends each seat its
  bundle reloads under that seat's tenant.
- A dispatch without a tenant is rejected at the invoker, and every task
  key (cancel control, waiters, live tasks, the task response stream,
  the workflow-runs-by-task index) is built under a tenant; a caller
  without one gets an error instead of an unprefixed key.
- The workflow builder refuses to register without the caller's principal
  and tenant, and refuses to replace, unregister or export a `user.*`
  workflow that carries no owner metadata.
- Manage and Chat Explorer share one sign-in per browser.
- Firecracker hosts default to vault lease mode
  (`MOTET_FC_GUEST_VAULT_MODE=lease`): a seat reads the vault with its
  lease through `MOTET_FC_GUEST_VAULT_RESOLVE_URL` and never holds the
  master key. `master_key` mode is opt-in, and the control plane treats a
  host that does not report a mode as a lease host.
- `taskiq-redis` is pinned below 1.3.
- Postgres runs with pgvector: the `pgvector/pgvector` images on the local
  (Postgres 15) and test (Postgres 16) stacks, and the hosts' Postgres
  image installs it. The change log's vectors (`records.kv.embedding`) are
  pgvector vectors, and the searches over shelved conversations rank in
  Postgres by cosine distance. A local stack's Postgres container is
  recreated on the next `up`.
- A `file://` bundle repo is cloned at the requested ref like any other
  remote, not read from its working tree.
- Browser sign-in stores tokens only under an app's storage prefix
  (`motet_*` for Manage and Chat Explorer); a sign-in for any other page
  stores none.
- `motet` and `motet-cli` run `motet_sdk.cli:main`.

### Removed
- The tool context manager (`ContextManager`, `ContextRequirement`) and the
  `contextualize_observation` and `context_requirement` arguments of
  `ToolRegistry.register`.
- The `python3.11` bundle runtime, and with it the `bundle-base` image (the
  base dependencies and the SDK a bundle process ran on): no image is built,
  published or pulled at `bundle-base:<tag>`, which now names only the
  registry and tag each runtime's base is found beside. A hosted bundle that
  declares no requirements is built like any other (the SDK alone) instead
  of being pinned to the base. A bundle published on `python3.11` must be
  published again.
- `core.worker_exec` (`argv`, `bundle_id`, `workspace_mode`,
  `workspace_image_stack`) and `core.workspace_shell_exec` (`lifetime`,
  `image_stack`), with no aliases; `MOTET_WORKSPACE_ENABLED`,
  `MOTET_WORKER_EXEC_DEFAULT_CWD_ROOT` and
  `MOTET_WORKER_EXEC_REUSE_ALLOWLIST_AS_CWD`; the loop's bundle-path
  rewriting of exec arguments.
- `WorkerCapability` (runtime and SDK), `required_capabilities` and
  `capability_inference` on commands and tools, `capabilities_used` in
  command metadata (now `component`), bundle targeting `worker_tags`,
  `MOTET_WORKER_MEDIA_PROCESSING`, `MOTET_EDGE_ALLOW_PLATFORM_LIFECYCLE`,
  and `MOTET_EMBEDDING_TOPOLOGY=auto`. ffmpeg and Whisper leave the worker
  image. The test echo commands leave the production registry; a test
  stack loads them through `MOTET_TEST_COMMAND_MODULES`.
- `core.cost_report`. Admin cost reads are `motet_admin.get_cost_summary`
  and the cost API.
- Bundle code no longer runs in a standard worker's process. Every bundle
  with commands or tools runs in its own bundle process on its bundle
  seat, whoever publishes it; other workers register its commands and
  tools as proxies from the descriptors its describe stored at publish.
  The SDK runtime bridge goes with it. Only the platform publishes a
  bundle without code.
- `on_loop` on `@motet.command` / `@motet.tool`, and
  `motet_sdk.run_on_loop_check`: a bundle's calls run on its bundle
  process's threads. Work that needs loop scheduling is a core command.
- Workers no longer publish a bundle's discovery entries: the deploy
  writes them from the version's catalog for every installing owner, and
  `core.propagate_bundle` writes any that are missing.
- The per-tenant hosted set (`{tenant}:bundle_registry:hosted` and its
  `catalog.bundle_names` rows; migration 0024 deletes them). A bundle
  command, tool call or handler batch goes to its bundle seat by name,
  and an install's catalog says whether it has code.
- `command_capabilities`, `command_descriptions` and `command_schemas` in
  a bundle's catalog. `GET /api/v1/commands` reads a bundle command's
  description and schema from its describe descriptor, and the catalog's
  `commands`, `tools` and `handlers` are the describe's at publish.
- `motet-cli bundle check --platform-bundle` no longer imports the bundle
  in the local interpreter: a bundle without code has nothing to describe.
- `required_capabilities`, `capability_inference` and `preferred_pool_type`
  on a bundle's `@motet.command`. A bundle's commands run on its own seat;
  bundle lint, `motet-cli bundle lint` and publish refuse the keywords, and
  describe output and descriptors carry no capabilities. Bundle code
  reaches a capability through the core tool that has it, e.g.
  `motet.tools.execute("core.device_shell", ...)`.
- The `admin`, `operator` and `motet_admin` roles grant nothing and are
  refused on service accounts; `budget_admin` is folded into
  `tenant-admin`; the `ops_dashboard` principal id is no longer special.
- `MOTET_TENANT_GLOBAL_IDS` and the `tenant_scope=global` claim: only a
  platform admin acts across tenants, and a `tenant_scope` claim in a token
  is ignored.
- The root `requirements.txt`, the per-image requirements lists, and the
  unused `langchain`, `langchain-community`, `weaviate-client` and
  `pinecone-client` runtime dependencies.
- WireGuard and edge workers: a device is no longer a worker on the
  stack's network. The WireGuard server, device peers and keys, the edge
  access modes, the `MOTET_WIREGUARD_*` and `MOTET_WG_*` settings, UDP
  51820 and the edge compose files are gone; a machine connects with
  `motet-device`.
- The catch-all catalog tenant; operator identity is the `platform`
  tenant, and `motet-global` is no longer an alias for it.
- The `default` and `default-tenant` fallbacks: seats are refused those
  encryption keys.
- Every read of an older data layout: `imf:`-prefixed and unprefixed
  keys, older vault key names, historical encryption bindings, the
  shared memory vector index, token-named service-account records,
  unsealed refresh tokens, untenanted schedules. Data from 0.2.x is not
  carried over.
- Old names: `MOTET_WORKER_LIFECYCLE_WORKER_ID` (use
  `MOTET_PLATFORM_WORKER_ID`), `MOTET_GPU_ENABLED` (use
  `MOTET_LOCAL_INFERENCE_ENABLED`), `MOTET_INTENT_SKIP_REASONING_FOR_SIMPLE`
  (use `MOTET_TURN_GATE_SKIP_SIMPLE`), `MOTET_EDGE_AUTH_TOKEN` for the vault
  client (use `MOTET_VAULT_AUTH_TOKEN`), `MOTET_FC_MAC_HOST` (use
  `MOTET_FC_COMPOSE_HOST`), `MOTET_MCP_SERVERS_JSON`.
- Compatibility aliases: the chat request's `persona`, the refresh
  response's `token`, the OAuth status `server_id`, `cloud_edge_*` device
  worker ids, `tasks list`, old edge compose file names and `device logs`
  service names, the MCP transport names `subprocess` / `streamable_http`,
  `mcp/mcp.yaml` and the `servers:` map in bundles, surface `surface_id` /
  `name`, agent `explicit_tools`, workflow steps without `command_type`
  and the step `id` alias in the builder.
- MCP pool settings (`auto_scaling`, `min_instances`, `max_instances`,
  `instances > 1`) are errors.
- Firecracker shelves read only versioned entries whose record carries
  every field; hosts adopt only seats that recorded their provenance.
- `@distributed_command`: `@motet.command` is the one command decorator.
- The `motet.cli`, `motet.core.services` and `motet.services` re-export
  packages, and the package-level re-exports of `motet`, `motet.core`,
  `motet.core.orchestration`, `motet.core.distributed` and
  `motet.core.models.local`: import each name from its defining module.
- `GET /api/v1/oauth/providers`, `DELETE /api/v1/debug/tasks/{task_id}`
  and `GET /api/v1/bundles/{bundle_id}/credentials`.
- `MOTET_OPENAI_API_MODE` and the `gpt-4o-mini-chat` and
  `gpt-4.1-mini-chat` aliases (a request or profile can still choose the
  `chat_completions` adapter); the `claude-sonnet-4-20250514` and
  `claude-opus-4-20250514` specs; `fallback_adapters` on model specs and
  in `GET /api/v1/models`; `api_mode` in model usage (migration 0021).
- Settings nothing read: `MOTET_PGVECTOR_DSN`, `vector_backend` and 33
  other `Config` fields, and environment variables set in compose and
  deployer templates that nothing read.
- `operations/` (Prometheus, Grafana and pgAdmin config no stack ran),
  the `Makefile`, `sql/init.sql`, the HAProxy config, the
  `external/web-search-mcp` submodule, and one-shot and proof-of-concept
  scripts.

### Fixed
- `motet auth login --device` signs in on a stack whose Keycloak client
  requires PKCE, the shipped realm's among them. `POST /api/v1/auth/device`
  requires `code_challenge` and `POST /api/v1/auth/device/token` requires
  `code_verifier`; the secret stays in the CLI.
- `core.http_get_browser` no longer waits 30 seconds on a page that has no
  `<meta name="description">` tag: the tag is read from the page as it
  loaded, not waited for.
- A turn's pinned tools are never cut by `max_tools`: a code turn pins
  seven tools beside the four permanent ones, and with a limit of 8 the
  default agent lost three of them (file write, text edit and the
  workspace listing). The limit now bounds only the names carried over
  from earlier turns.
- A tool result carried as a view keeps its `meta` (a fan-out's child
  conversation cards and fetched-page keys), `media` and `staged_media`, up to a
  quarter of the view; a long `core.spawn_agents` fan-in kept its write-ups'
  start and end but lost its child cards.
- A long tool result can be read to its end: `core.http_get` of a page over
  about 48,000 characters reached the model as status and headers only, and
  the stored copy lacked the body too. The whole result is now stored before
  anything is cut, the loop's clip is the only cut, and its marker names the
  characters cut and the `core.artifact_read` call (artifact id and
  `offset_chars`) that reads on from the next one.
- Catalog prices: gpt-5.4's output is $15 per million tokens, gpt-5.6 Terra
  $2 / $12 and gpt-5.6 Luna $0.20 / $1.20.
- A hosted bundle can store an artifact on an S3-backed stack.
  `motet.artifact_store.put(...)` from a bundle command failed with
  "obstore is required for the S3 artifact transport": bundle seats run
  `worker-base`, whose `base` dependency group did not carry obstore.
  obstore is in `base` now, so every worker image has it.
- A seat wake whose version is in the bucket no longer ranks every other
  host (a `/shelf` read each) before it starts on the version's own host;
  the other hosts are ranked only when that host passes the start on. A
  30-tenant wake burst made about 60 shelf reads that the host agents
  answer one at a time.
- A seat start reads its host's vault mode from the host observation
  (`lease` until one reports it) instead of the host's `/shelf`; a burst
  whose starts found the 60 s cache lapsed sent one `/shelf` read per start.
- The seat roll after a deploy waits for each host to finish its re-bake.
  A host lists the goldens not yet cut from its new disks (`stale_goldens`
  on `/shelf`); its seats roll once the list is empty, and a host that does
  not report it waits too. The roll used to drain seats while
  `enable-firecracker` was still re-baking, against an agent about to
  restart, and failed a worker surge and a bundle-seat hibernate.
- A bundle seat its host runs but routing skips (a drain that failed part
  way) is drained and started again by the next ensure instead of waited
  on for 90 s under its lock; a call for the bundle no longer stalls and
  the roll no longer gives up on the seat's lock.
- Deploy steps no longer read a failure as progress. A data migration's
  retry hint names the phase it ran (a bare `apply` would have run the
  contract migrations before the seat roll); the roll wait fails at once
  when its status cannot be read; the check of installed bundles before new
  goldens fails when the platform is not running or an install's package
  record is missing, and shows the import error; an unknown deploy phase is
  refused instead of running nothing.
- A seat's finishing wait that fails still stops it listening, so the seat
  is snapshotted rather than killed; the seat roll reports a failed release
  or a replacement without its id instead of guessing success; a malformed
  MCP server command is refused as malformed, and an HTTP service with no
  command fails at its owner.
- A command refused before it runs (its user grant under `enforce`, a seat
  request the platform does not serve) answers its caller at once with the
  refusal (`UserGrantRefused`, `SeatRequestRefused`), not "hard-killed or lost
  before wait outcome was stored" once the transport ends.
- A tenant's hosted bundle seats wake in parallel: a tool batch that names
  tools from several parked bundles waits for one seat start, not one per
  bundle, and a bundle seat's wake no longer waits for the tenant's release
  to finish. A release leaves a bundle seat that is being woken running.
- Releasing a tenant while its worker runs a command no longer holds that
  command for the whole drain timeout (60 s) and then fails it. The
  children the command sends (a model call, a memory write) came back to
  no worker and asked for a wake that waited on the release. A leaving
  Firecracker worker now takes what its own commands send and keeps
  reading its stream until nothing runs in it, so the release finishes as
  soon as the work does.
- A bundle that declares surfaces (`config/surfaces.yaml`, such as
  `cursor`) loads on worker seats: the platform registers its surfaces at
  publish, hot deploy and propagate, and a worker no longer tries to write
  the shared catalog, which the Valkey gateway refuses to a seat.
- An MCP call to a service that needs a credential (GitHub, Google
  Workspace, Zoom) fails at once with the reason when the credential is
  refused or not connected ("GitHub is not connected for this user: connect
  it, then call again"), instead of starting the server without it and
  waiting out the 30 s timeout.
- `@motet.command(streaming_enabled=True, stream_key=...)` in a bundle sets
  the command's stream again: describe reports both, the catalog keeps
  them, and the command a caller builds writes to that stream (the caller's
  `data.stream_key` still wins). The declared key had been ignored for
  every bundle running in its own bundle process.
- A stream a command names (a declared `stream_key`, `auto`, or a
  per-event `stream_key`) is written under the command's tenant
  (`{tenant}:{key}`). An unprefixed stream was refused by the Valkey
  gateway on any seat.
- Any tenant member could create a service account with any roles,
  `admin` included, and so mint a token that reached every tenant. Service
  accounts are now managed by the tenant's admin (roles it holds) or a
  platform admin.
- A member of the `platform` tenant with no role could create, disable and
  delete tenants (the catalog gate accepted the global-scope claim), and a
  principal holding `admin` in any tenant could read and delete any
  tenant's artifacts, memories and spend by naming the tenant.
- .odt and .rtf attachments came back as empty text and .pptx fell back
  to a raw XML read: the worker and API images now carry odfpy, striprtf
  and python-pptx.
- Deleting a platform vault credential removed it (it deleted a
  `None:`-prefixed key and reported success).
- The transcript sequence counter no longer expires 30 days after a
  conversation's first turn (which restarted numbering at 1).
- Clearing memory vectors by type or tag reaches the tenant's documents.

## [0.2.3] - 2026-09-11

The snapshot after 0.2.2: DeepSeek-V4.1-Flash and the live Kimi catalog
(K2.6 / K2.7 / K3 reasoning), plus `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`
aliases so Chat Explorer sees those models as keyed. HTTP `/api/v1` is
unchanged.

### Added
- DeepSeek-V4.1-Flash (`deepseek-v4.1-flash`, wire `deepseek-flash`) with a
  floating `deepseek-flash` alias. Off-peak pricing, vision, and MIT
  provenance are refreshed; V4 ids stay as compatibility entries so cost
  estimates track Flash after the Pro cutover.
- Moonshot Kimi K2.6 (`kimi-k2.6`) and K2.7 Code Highspeed
  (`kimi-k2.7-code-highspeed`). The adapter treats K2.6 thinking as
  toggleable, K2.7 thinking as always-on, and K3 `reasoning_effort` as
  `low|high|max`. Formula web search stays unregistered.

### Fixed
- OpenAI and Anthropic accept unprefixed `OPENAI_API_KEY` and
  `ANTHROPIC_API_KEY` the same way Gemini, xAI, and Moonshot already alias
  vendor env names. AWS and local `.env` files set those names, so Chat
  Explorer listed those models as unkeyed.
- Moonshot registry matches the live Kimi catalog: dead K2.5 / K2 preview
  specs that now 404 are retired.

## [0.2.2] - 2026-09-10

The snapshot after 0.2.1: tool-produced images persist as artifacts and
render in Chat Explorer, Playwright screenshots stay at capture resolution
with a run-scoped browser, and snapshot observations keep a 48k article
head. HTTP `/api/v1` is unchanged.

### Added
- Anthropic cache diagnostics opt-in (`anthropic_cache_diagnostics` /
  `anthropic_previous_message_id`) so a live cache miss reports
  `cache_miss_reason` instead of only rewrite token counts.
- OpenAI GPT-6 Astra (`gpt-6-astra`) in the model registry: 128k max
  output, Responses default with Chat Completions fallback, `openai.web_search`,
  and $10 / $50 per 1M token pricing (cached input $1; cache writes $12.50).
  Responses accepts reasoning effort `max`; Chat Completions still clamps to
  `xhigh`.
- Tools whose product is an image opt in with
  `RegisteredTool.presentation.observation_media=image`. The loop offloads
  in-band pixels to a tool artifact and attaches a `MediaPart` sidecar
  when the model has vision (`core.image_generation`, `core.clipboard_read`,
  Playwright `browser_take_screenshot`). A text `http_get_browser` fetch
  does not attach; `screenshot=true` does via the result `media` list.
  `presentation.drop_arguments` hides named parameters from the model
  schema and strips them at execution. Playwright screenshot drops
  `filename` so the MCP result keeps in-band image content.
- Manage workflows can download a loaded definition as bundle-shaped YAML
  from the actions column.

### Fixed
- Gemini live calls no longer crash on retry with
  `aiohttp.ClientConnectorDNSError` missing. Floor is now `aiohttp>=3.10.11`
  so `google-genai` can classify DNS failures (the class landed in 3.10.11;
  3.10.5 was still installable under the old `>=3.9.0` pin).
- `WorkflowExecutionData.conversation_scope` omitted by `motet.workflows.run`
  and HTTP run now uses the registered workflow's scope (so
  `navigate_screenshot` still mints a run-scoped browser) instead of
  forcing `inherit`.

### Changed
- `workflow_navigate_screenshot` sets `conversation_scope: run`:
  one child conversation (and Playwright browser) per run, shared by
  navigate then screenshot. Two parallel captures no longer race on the
  parent chat's browser. Workflow `conversation_scope` is `inherit` or
  `run`; a step uses `inherit` or `step`.
- Chat Explorer paints loop failures on the live bubble (`agentic_loop_error`
  is forwarded as SSE `error`; `end` with `stop_reason=error` replaces
  earlier tokens with the failure text). The model-rendering boundary fits
  vision images to 4096px on a side (DCI 4K width) so a tall Playwright screenshot cannot
  400 Anthropic's 8000px limit; the lightbox still uses the stored original.
- Playwright MCP is `@playwright/mcp@0.0.80` so `browser_take_screenshot`
  returns the captured pixels instead of shrinking them to Claude's 1568px
  / 1.15MP vision cap. The default context is 1920×1080 at `deviceScaleFactor`
  2 (pass `scale=device` on the tool for a 2× bitmap).
- Chat Explorer renders tool-produced images with the same FileCard
  thumbnail and lightbox as user uploads.
- Conversation GET returns assistant-turn `media` (the same artifact-backed
  image list as the live `end` event) so Chat Explorer can redraw a
  screenshot after reload. `store_turn_transcript` stamps it as
  display-only metadata; the next model turn does not replay it.
- MCP stdio stdout is read in chunks and split on newline instead of
  `StreamReader.readline()`, so a Playwright screenshot JSON-RPC line
  larger than the 1 MiB reader cap is published instead of dropped
  (which previously looked like a 30s MCP client timeout). Handshake
  and the live loop share one reader per pipe so leftover bytes after
  `initialize` are not dropped.
- Observation image bytes persist through `create_artifact` (filename,
  conversation scope, image derivations) instead of a raw store put.
  Clipboard images use the same helper; non-image clipboard binaries
  still use a store put.
- Snapshot tool observations keep a 48k article start instead of an 8k
  tail, so a fetch-then-answer turn can write up without a default
  `artifact_read`. Clip side is `RegisteredTool.presentation.observation_clip`
  (`head` or `tail`, default `tail`): built-ins set it on register
  (`core.http_get`, `core.http_get_browser`, `core.web_search`); MCP YAML
  merges a service default with per-tool overrides (Playwright page reads
  are head). CLI / exec / click stay on the 8k tail.
  `MOTET_AGENTIC_SNAPSHOT_OBSERVATION_MAX_CHARS` overrides the head budget.

## [0.2.1] - 2026-09-08

The snapshot after 0.2.0: workflow step waits use the same journaled re-entry
as turn waits, and Chat Explorer remembers model and thinking per conversation.
HTTP `/api/v1` is unchanged.

### Added
- `MOTET_WORKFLOW_SUSPEND_WAITS` (default on for local compose and EC2):
  `workflow_execution` / `resume_workflow` are `resumable=True` and suspend
  step `do` / parallel-level `join` instead of parking. Set `0` or `off` to
  park. Domain `PAUSED` (handback / elicitation / operator) is unchanged.
- Isolate, workflow-run, and spawn-child ids are allocated once per command
  (or step) so journal re-entry reuses the same conversations.

### Changed
- Chat Explorer persists model and thinking per conversation. Switching chats
  restores that thread; a new chat copies the last saved setting.
- Bundle YAML steps use the map key as the graph id. `step_id` is optional
  in YAML (the loader copies the key) and still required on the command list.
- Manage task-flow keeps executing / suspended on the graph key only.

### Fixed
- A fast child resume no longer drops the slice: the continuation node is
  marked `resuming` before the Taskiq message is queued.
- Unprefixed workflow `command_type` values resolve the same way validation
  does (`test_decorator_command` → `core.test_decorator_command`).

## [0.2.0] - 2026-09-07

The snapshot after 0.1.2: Taskiq command transport, resumable commands, and
obstore for S3 artifacts. HTTP `/api/v1` is unchanged. The command-author
contract grows two opt-in flags (`on_loop`, `resumable` / `suspend=True`);
defaults keep 0.1.2 placement and parked waits.

### Added
- Resumable commands: `@motet.command(resumable=True)` and `suspend=True` on
  `do` / `join` / `apply` / `maybe`. The worker slice ends for the wait; the
  body re-enters from the top and replays completed children from a journal.
- Manage task-flow shows a suspended command as in-progress (`suspended`,
  `resume_epoch`).
- `MOTET_TURN_SUSPEND_WAITS` (default on for local compose and EC2): the
  turn's model call, tool batch, and spawn join suspend instead of parking.
  Set `0` or `off` to park. The test compose stays unset so CI keeps the
  parked path.
- `motet_sdk.run_resume_check` so a resumable body fails in CI on unstable
  call order or a twice-executed child.
- `@motet.command(on_loop=True)` / `@motet.tool(on_loop=True)`: bundle code
  may run on the Taskiq portal. Default stays the thread pool. Orthogonal
  to `resumable`.

### Changed
- Commands enqueue and run on Taskiq (Valkey streams). Celery is removed.
- Sync command bodies on the Taskiq worker open a portal so parks and I/O
  yield the loop: portal Redis facade, official async provider SDKs, and
  `run_async_safe` / `run_blocking_io`.
- S3 artifact object I/O uses obstore. Instance role and `AWS_PROFILE` go
  through `Boto3CredentialProvider`. Envelope encryption, Redis indexes, and
  SSE for raw video are unchanged.
- Long hops that pinned the worker loop now yield: Taskiq kicks
  (`wrap_future` plus a batch `kiq` for `join` / `apply` / spawn children),
  S3 object `*_async`, and hosted video transcription via `portal_request`.
- MotetContext is the typed SDK surface; vault identity binds on the context.

### Fixed
- Raw-video metadata rehydrates from `{id}.bin.metadata.json` after a Redis
  flush (recovery used to look only at the envelope sidecar).
- Worker heartbeat no longer sticks Manage Active after a slice ends.
- Hosted video transcription no longer blocks the worker loop for up to 300s
  per chunk.

## [0.1.2] - 2026-08-31

### Added
- Isolated spawn-child conversations: each `core.spawn_agents` child is its own
  conversation with parent/root pointers, a first-turn brief and reply, and a card
  on the parent turn. Chat Explorer opens those cards as real chats.
- `core.subagent` follow-up while the child stays listed under the parent chat agent.
- `parent_conversation_id` on conversation list and GET (`null` for roots).
- Persist and restore thinking, tool summaries, and chat cost across reload.
- Chat Explorer can stream more than one conversation at once and shows in-flight
  list state.
- Evaluation/public snapshots include the Chat Explorer and Manage screenshots
  (`docs/images/`) so the README and Chat Explorer onboarding embeds render.

### Changed
- Deleting a parent conversation also clears its isolated children.
- `prepare_context` skips empty-query memory recall (the 60s timeout path).
- Expert-panel `discuss` puts the topic on a user message and defaults to o3-mini.

### Fixed
- Memory store no longer files a row under a caller-supplied `conversation_id`.
- A spawn card is kept for each child even when one transcript persist fails.
- Chat Explorer pins the live stream and auto-title to the owning conversation.

## [0.1.1] - 2026-08-28

### Added
- Local-stack sign-in docs: seeded Keycloak users (`motet-admin`, `acme-user`) in Quick Start
  and Chat Explorer, so the first `local up` has a path through the SSO page.

### Changed
- Prometheus series on `/metrics` use the `motet_` prefix (`motet_requests_total`,
  `motet_auth_attempts_total`, tool/model/breaker/scheduler series). The `imf_`
  names are not emitted.
- Public quick start no longer requires `docker login ghcr.io` for `ghcr.io/motet-ai` images.

## [0.1.0] - 2026-06-18

### Added
- Public/prospect repository policy describing the clean-history source-available
  distribution model.
- Public export script for generating FSL/Apache-preserving release snapshots.
- `.env.example`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, and `COMMERCIAL_LICENSE.md`
  for public repository readiness.
- Pre-release code quality review and remediation (ADR-0091)
- `CONTRIBUTING.md` for external contributors
- This `CHANGELOG.md` for tracking project changes
- Configurable CORS origins via `MOTET_CORS_ALLOWED_ORIGINS` (replaces wildcard default)
- Configurable vault salt via `MOTET_VAULT_SALT` (replaces hardcoded salt)
- Optional auth gating for operational endpoints via `MOTET_REQUIRE_AUTH_FOR_OPS_ENDPOINTS`

### Changed
- ADR-0080 amended to make the runtime source-available under FSL/commercial terms via
  a clean public/prospect repository, with hardened images reserved for managed or
  enterprise packaging.
- README and onboarding docs updated for the `motet-ai/motet` public repository.
- Debug endpoints (`/api/v1/debug/*`) now require authentication in addition to debug mode
- Auth debug claims endpoint (`/api/v1/auth/debug/claims`) now requires debug mode and authentication
- Auth debug claims endpoint no longer returns raw JWT claims or token previews on error
- CORS middleware only added when origins are explicitly configured (no more wildcard default)

### Security
- Fixed CORS configuration allowing credentials from any origin
- Fixed unauthenticated access to debug endpoints that could expose command data and allow task deletion
- Fixed unauthenticated JWT claims inspection endpoint that decoded tokens without verification
- Fixed hardcoded PBKDF2 salt in vault service
- Added optional authentication for `/metrics`, `/ops`, and `/managers/status` endpoints

### Fixed
- License references in README.md now correctly reference FSL-1.1-ALv2 and Apache 2.0 (was incorrectly stating MIT)
- Eliminated all bare `except:` clauses (10 instances across 5 files) — replaced with `except Exception:`
- Added justifying comments and debug logging to ~85 silent `except Exception: pass` blocks across the codebase
- Created GitHub issue (#80) to track resolution of 20+ TODO/FIXME/HACK comments
