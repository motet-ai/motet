## Package: skills

**Bundle-resident and filesystem SKILL.md lifecycle** — parse, register, assemble catalog text for the model, and load the turn's active skills. Canonical **`SkillRef`** rows ride **`LLMRequest`** for tracing; adapters do not reinterpret them.

### Purpose

- **Discovery**: Locate `SKILL.md` docs for loaded bundles, and in the server's `.agents/skills` folders when `MOTET_ENABLE_FILESYSTEM_SKILLS` is on (local stack only).
- **Registration**: Maintain an in-process **`SkillRegistry`** of bundle skills keyed by **`{bundle_id}.{name}`** (`name` is the SKILL frontmatter slug), each with its install's targeting.
- **The turn's skill list**: One list per turn, from **`AgentConfig.skill_mode`** plus **`skill_ids`** over the skills installed for the turn's tenant and project. The catalog, skill search in `core.tools_search`, the active skills, `core.activate_skill`, `core.skill_shell` and the loop's tool schemas all read it.
- **Network**: A bundle skill's scripts may reach what its bundle install's policy allows (`config/exec.yaml` `network`; `motet.core.bundles.exec_approval.skill_network`). `core.activate_skill` answers it and shows it on the activation's row in chat.
- **Scripts**: A skill is `SKILL.md`, its scripts and its bundle's `config/exec.yaml`. `SKILL.md` is the only place it describes its commands, which the model runs with `core.skill_shell` from the skill's folder; a skill registers no tools of its own.

### Core components

#### Parsing (`parser.py`)

Frontmatter plus markdown body parsing into **`ParsedSkillDoc`** for downstream assembly and hashing. Parsing is lenient: departures from the public constraints (name length and characters, non-string `metadata`, unquoted colons in YAML) land in **`ParsedSkillDoc.issues`** and the skill still parses. Loaders log the issues; bundle lint reports each one as an error, except non-string `metadata`, an over-long description or `compatibility`, and an unquoted colon, which it warns about. A skill without a description, or whose YAML still does not parse, raises and is skipped.

#### Filesystem (`filesystem.py`)

**`filesystem_skills`** scans the server-configured roots (`MOTET_PROJECT_ROOT` or the working directory, the server user's home, `MOTET_SKILL_PATHS`) and returns records without registering them. Off unless `MOTET_ENABLE_FILESYSTEM_SKILLS` is true.

#### Registry (`registry.py`)

**`RegisteredSkill`**, **`get_skill_registry`**, and mutations used when bundles load/unload. A standard worker registers a `skills` bundle's skills from its catalog, before the bundle's files are on the worker; code that reads a skill's files calls **`RegisteredSkill.files_ready()`**, which fetches and unpacks the bundle's package the first time.

#### The turn's skill list (`turn_skills.py`)

**`build_turn_skills`** builds the list; the turn hook stamps its ids into the command metadata as **`turn_skill_ids`**, and **`turn_skills_from_metadata`** rebuilds it inside a skill tool for the tool's own tenant and project. **`TurnSkills.resolve`** raises **`SkillRefused`** naming the cause for a skill outside the list. **`TurnSkills.catalog_listed`**, decided once by `build_turn_skills` and stamped as **`turn_skill_catalog_listed`**, says whether the prompt lists the whole catalog: always for a `skill_ids` allowlist, and for a discovery-mode list up to `MOTET_SKILL_CATALOG_MAX_LISTED` skills; past that **`build_skill_catalog_for_turn`** returns one line pointing at `core.tools_search`, which ranks the skills bundles publish into the discovery catalog and returns only the turn's. **`offered_skill_tools`** holds the loop's schemas to the list (`name` an enum while the catalog is listed; no skill tools without a list). The conversation's active skills ride the same metadata as **`active_skill_ids`**: the hook reads the ids the latest root turn stored on its transcript assistant message (**`active_skills_transcript_metadata`** writes them at finalize), and **`mark_skill_active`** adds a skill `core.activate_skill` loaded, so a repeat answers "already active".

#### Assembly (`assembly.py`)

**`build_skill_catalog_for_turn`**, **`active_skills_for_turn`** (carried skills plus the ones the user names with `/name` or `$name`, as protected `agent_skill` system messages) and **`activate_skill_record`** (the activation text: body, `compatibility`, resources; `allowed-tools` is not shown), each over the turn's list.

### Notes

- Skill identifiers are stable **`{bundle_id}.{name}`** strings; align HTTP/API payloads and tests with that form.
- For HTTP surface (list/import/activation), see **`motet/interfaces/api/v1/skills.py`**.

### Related

- SDK and bundle authoring: **`motet-sdk/`** and **`docs/developer_onboarding/`**.
