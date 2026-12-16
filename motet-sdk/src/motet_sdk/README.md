## Package: motet_sdk

**Bundle-author surface** for Motet: protocol types, command decorator, manifest validation, concurrency helpers, and CLI — without importing the **`motet`** runtime. A bundle's code runs in its own bundle process on its bundle seat, where every `motet.*` call is an upcall the seat's runtime serves.

### Purpose

- **`motet`**: `@motet.command` and `@motet.tool` register commands and tools that run in the bundle's process on its bundle seat.
- **`MotetContext`**: Typed access to tools, memory (`motet.do`, `motet.join`, etc. as documented in SDK), vault (`get_credential` / `store_credential` / `get_api_key` — identity is this context), and composition helpers the protocol exposes.
- **`MockMotetContext`**: Unit-test doubles that avoid a live stack.
- **`load_manifest` / `validate_manifest`**: Authoring-time validation of **`manifest.yaml`**.
- **Concurrency**: Pool-agnostic primitives and **`run_async_safe`** on stdlib threading, as the bundle process runs them.

### Core layout

| Module / path | Role |
|---------------|------|
| **`__init__.py`** | Curated public exports (see **`__all__`**) |
| **`context.py`** | **`MotetContext`** protocol surface |
| **`command.py`** | **`get_motet_context`**, **`resolve_current_identity`** |
| **`concurrency.py`** | Lock/sleep/executor/thread helpers + **`run_async_safe`** |
| **`models.py`** | Shared Pydantic/command metadata types, and what **`motet.memory`** returns (**`Fact`**, **`FactRef`**, **`StoreResult`**, **`ForgetResult`**) and **`motet.conversations.search`** returns (**`ConversationSearchResult`**, **`ConversationMatch`**, **`ConversationPassage`**, **`DateRange`**) |
| **`manifest.py`** | **`BundleManifest`**, load/validate |
| **`seat_resources.py`** | A manifest's **`resources`** (**`min_size`**, a tools bundle's **`max_seats`**): the classes each type runs in, **`resources_problems`** (lint), **`declared_resources`** (the catalog's pair), **`publisher_cap_problem`** (publish), **`default_size`** (pure; lint, publish and the install settings call it) |
| **`inline_script.py`** | A skill script's PEP 723 **`# /// script`** block: **`inline_scripts`** finds and reads them (a **`*.py`** file in a skill folder, or a file whose shebang runs **`uv run`**, with its lockfile), **`InlineScript.problems`** names what publish refuses, **`inline_dependencies_sha256`** is the hash the catalog records |
| **`skill_frontmatter.py`** | A **`SKILL.md`**'s frontmatter, read as the platform reads it (**`split_frontmatter`**, **`load_frontmatter`**: a byte-order mark, **`\r\n`** line ends, unquoted **`: `** values retried quoted; **`read_frontmatter`**: the mapping or **`{}`**), and the skill name rule (**`SKILL_NAME_RE`**, **`SKILL_NAME_MAX`**) |
| **`skill_links.py`** | Links between a bundle's skills (**`skill_links`**: a skill's **`../<sibling>/`** links, and the ones that break), **`generates_skills`**, and the programs a skill needs (**`required_programs`**: **`metadata.openclaw.requires.bins`** or **`metadata.requires-bins`**) |
| **`skills_import.py`** | **`import_skills`**: Agent Skills folders from a clone or unpacked archive as a **`skills`** bundle, each folder unchanged under its **`SKILL.md`** name, with a manifest, **`config/exec.yaml`** (stack **`code`**, network **`none`** unless named), **`config/source.yaml`** and a preview (skills, skipped folders and why, licenses, scripts' packages, programs, links); **`unpack_zip`** refuses entries that leave the folder or are links; **`zip_source`** (an archive as a source: its one top folder, a path in it, the record with its sha256), **`parse_network`** and **`slug`** are what the CLI and the platform's import share |
| **`permissions.py`** | The permission policy a seat applies: parse a manifest's **`permissions`** block, **`refusal`**, **`command_refusal`**, **`tool_refusal`** (a core tool that reaches a governed area needs that area too: memory, conversations, artifacts, models, agents or credentials), **`bundle_refused_tool`** (the tools bundle code never runs: the schedule tools, `core.workflow_builder`, `core.lockbox_remove`, `motet_admin.*`), **`upcall_refusal`** (pure; the runtime, the linter and **`bundle check`** call it) |
| **`bundle_build/`** | A hosted bundle's image recipe (**`bundle.Dockerfile`**, **`build_bundle_env.py`**, **`bundle-build.txt`**, and **`python_bytecode.py`**, which compiles the image's packages to unchecked-hash bytecode and checks it; Motet's own images run the same file), a skills bundle's inline (PEP 723) dependencies build (**`build_inline_env.py`**, **`inline_index`**, **`write_exec_context`**), the content key, the base identity (**`python -m motet_sdk.bundle_build.identity`**), describe inside an image, **`check.py`** (**`bundle check`**), **`contract.py`** (the SDK's contract checks **`bundle lint`** and **`bundle check`** add: manifest schema and name, names imported from **`motet_sdk`**, **`@motet.tool`** descriptions), **`run.py`** (**`bundle run`**'s container pair) and **`testrun.py`** with **`test.Dockerfile`** / **`bundle-test.txt`** (**`bundle test`**) |
| **`motet_namespace.py`** | **`motet`** namespace: **`@motet.command`**, **`@motet.tool`**, **`@motet.on_hibernate`**, **`@motet.on_wake`** |
| **`preparation.py`** | Bundle-facing artifact preparation manifest types |
| **`bundle_credentials.py`** | A bundle's private credential space: **`bundle_credential_id`** maps a short name to **`bundle:{bundle}:{name}`** (or **`bundle:{bundle}:user:{principal}:{name}`** for **`scope="user"`**), the manifest's **`secrets:`** (**`parse_secrets`**), **`BundleSecretMissing`** for a required secret that is not set (pure; the runtime's vault helper, the bundle process servicer, the vault and bundle APIs and **`LocalRuntime`** call it) |
| **`vault_ids.py`** | The vault ids no bundle code reads or changes (platform-shared and **`platform:`** credentials, tenant encryption keys, a tenant's own provider keys **`provider:{provider}`**, and a person's own entries: their sign-in **`oauth:tokens:…`** and a token in their Lockbox **`lockbox:entry:…`**) and the **`PermissionError`** message **`motet.vault`** raises for them (pure; the runtime's vault helper and API and **`LocalRuntime`** call it) |
| **`tool_description.py`** | The model-facing tool description check: **`description_problems`** (when to use, when not, returns), **`undescribed_parameters`**, **`wire_tool_references`** / **`canonical_name`**, **`normalize_tool_name`** (the registry name for a name a model wrote as an argument; the runtime's dispatcher and the permission policy share it), **`model_tool_name`** (exported from **`motet_sdk`**: a tool name for text a tool returns) (pure, standard library; **`motet bundle lint`** and the runtime's built-in tool test call it) |
| **`testing.py`** | **`MockMotetContext`**, **`run_hibernate_wake_cycle`**, the in-memory doubles **`MemoryState`**, **`MemoryFacts`** (**`motet.memory`**) and **`MemoryConversations`** (**`motet.conversations`**), both also **`LocalRuntime`**'s, **`MemoryArtifactStore`**, **`RecordingEventBus`**, and **`LocalRuntime`** (from **`local_runtime.py`**) |
| **`local_runtime.py`** | **`LocalRuntime`**: a seat's runtime stand-in for one bundle process (local fakes behind every upcall, the seat's permission policy and egress rule, every message validated); **`python -m motet_sdk.local_runtime serve`** is the stand-in container of **`motet bundle run`**; **`MOTET_LOCAL_BUNDLE_HOST`** names the command the **`plain`** launcher runs in place of **`python -m motet_sdk.process.host`** (a bundle process in another language) |
| **`process/`** | The bundle process: the wire, the interface description (**`interface_v1.json`**), the host that runs a bundle's code and **`RemoteMotetContext`**; **`runner.run_call`**, the one command runner the workspace seat and the person's device share (stdlib only) |
| **`link/`** | The device link (the **`link`** extra): the **`device_v1`** interface, the Noise IK session, the relay protocol and clients, and the device home the CLI writes and the device runtime reads |
| **`cli/`** | Full **`motet`** implementation — see **`cli/README.md`** |
| **`docker/`** | Compose assets used by **`motet local`** — see **`docker/README.md`** |

### Related

- Published package overview: **`motet-sdk/README.md`** (repository root of this package)
- Product-facing SDK narrative: **`docs/developer_onboarding/sdk-reference.md`** (full Motet repo)
