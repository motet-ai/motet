# core.agents — Agent Configuration Registry

Agent configuration and registry. Agent-related code lives under `core/agents` so the registry, resolution helpers, and built-in configs stay in one place.

## Contents

- **registry.py**: `AgentConfig`, `ToolFilter`, `TurnHooks`, `AgentConfigRegistry`, plus `resolve_tools`, `resolve_agent_id`, `ensure_conversation_id_prefix`, and built-in configs for `core.default`, `core.motet_admin`, and `core.subagent` (`builtin_subagent_config()`). Lookup from fully-qualified `agent_id` to config used when invoking `agent_turn`. Bare chat names are opt-in via `AgentConfig.aliases` only (not auto-claimed from `agent_id`). `selectable=False` agents are callable but omitted from new-chat pickers.
- **discovery.py**: `serialize_agent_config` / `list_visible_agents` for API and ops-dashboard, and `agent_for_tenant`: the qualified id and config of the agent a name means to an organization, for a process that loads no bundles (the API). A core agent comes from this process's registry; a bundle's agent comes from the catalogs of the bundles the organization has installed, with its aliases, allowed roles and allowed surfaces. The installed agents are read once per organization and kept until a bundle registry it reads changes generation. Every API route that needs an agent uses it. Serialization includes model overrides, loop limits, skills, metadata, surfaces, tool filter, turn hooks, output contract, and handoffs.
- **prompt_policy.py**: Turn prompt-assembly policies from `AgentConfig.metadata.prompt_policy` (default motet_system_primary vs `client_system_primary` for OpenAI-compat / Cursor backends). The agent's own prompt is marked `AUTHORED_PROMPT_KEY`, so tool names written canonically in it reach the model in the form its tool list shows; a client's system messages are not marked. The history budget never cuts the agent's prompt under either policy, nor Motet's memory facts block and Files section (`is_prompt_policy_protected`).

## Usage

```python
from motet.core.agents import get_agent_registry

registry = get_agent_registry
config = registry.get("core.motet_admin")
# config.system_prompt, config.tool_filter, config.turn_hooks, etc.
```

## Shortlist shape in discovery mode

**Meta-tool progressive disclosure** is the only discovery path. The tools segment of the provider cache prefix stays a small stable bag:

- Resident: `core.help`, `core.tools_search`, `core.tool_call`, `core.spawn_agents` (plus `required_tools` / keyword pins).
- `core.handoff` is in the catalog like `core.spawn_agents`. It is pinned when `AgentConfig.handoffs` is non-empty and depth is under 2; it is not always-sticky. The `handoffs` list is the grant.
- Catalog reachability: `core.tools_search` → `core.tool_call` (schemas in the observation tail).
- No per-turn embedding shortlist prelude — `FunctionDiscoveryVectorStore` is used on demand by `tools_search`.

The always-sticky members (4) and a turn's keyword pins are sent whatever `max_tools` is. `max_tools` bounds the names the conversation carries over from earlier turns: past it, the oldest carried-over names that are neither permanent nor pinned this turn leave. Size it at the always-sticky members plus the largest pin group (7, the workspace tools) or more, so a pinned group is still listed on the turn after the one that pinned it; the built-in agents use 12, and `tests/unit/core/test_tool_shortlist.py` holds them to that sum.

## Related

- **core/reasoning/react/**: `agent` command and `AgentData` (execution); this package holds *configuration* for that command.
