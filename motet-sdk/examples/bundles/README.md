# Bundle Examples

This directory contains SDK-oriented bundle examples. Each folder is one
bundle of one type (`tools`, `skills` or `app`). An example that needs more
than one type is several bundles under one namespace: `plan-mode` (an `app`
bundle with the agent) and `plan-mode-tools` (a `tools` bundle with its
tools) share the namespace `plan-mode`, so the names stay `plan-mode.*`, and
each names the other in `depends_on`. Publish both; the README sits with the
`app` bundle (or the `skills` bundle for `skills-demo`, whose agents are in
`skills-demo-app`).

- `hello-world`: minimal command + tool bundle (see `hello-world/README.md`)
- `celebs`: config-focused bundle with persona agents (see `celebs/README.md`)
- `get-news`: multi-step news aggregation workflow using browser-capable tooling
- `deep-research`: LLM planning, parallel fan-out, reports kept in bundle state, custom tools
- `content-review`: multi-perspective review with `motet.join`, `motet.maybe`, and sequential `motet.do` chains
- `expert-panel`, `background-thinker`: additional multi-agent / long-running patterns — see each bundle’s `README.md`
- `agent-watch`: event handlers — `@motet.on` over tenant tool failures (batched), a declared event chained to a diagnosis handler running as a service principal, a webhook handler with a `where` filter, all tested with `LocalRuntime.emit`; see `agent-watch/README.md`
- `roundtable`: facilitator pattern — an agent picks who speaks next at runtime via `agents.turn`, runs rounds through the agentic loop, and synthesizes from a shared transcript; the dynamic counterpart to `expert-panel`'s declared workflow. See `roundtable/README.md`
- `cursor`: OpenAI-compatible facade showcase — Cursor / IDE backend agent (`cursor.backend`) with client harness primary + Motet tools / handback; see `cursor/README.md`
- `openai-gateway`: OpenAI-compatible **passthrough** cookbook — Motet as a multi-provider drop-in gateway (no agents/tools; facade env + service account); see `openai-gateway/README.md`
- `langfuse-cms`: Langfuse Cloud prompt fetch/update for one agent + optional generation cost push (YAML fallback); see `langfuse-cms/README.md`
- `plan-mode`: inspectable planning — one agent writes structured plan/todos (JSON + markdown) as draft, `approve_plan` gate, then implements with todo progress; see `plan-mode/README.md`
- `skills-demo`: Agent Skills (Apache Anthropic skills + a Motet script skill); optional document skills via local fetch (gitignored); see `skills-demo/README.md`

Test fixtures that are intentionally test-specific (for example, failing lint
fixtures) remain under `tests/bundles` in the main Motet repo.
