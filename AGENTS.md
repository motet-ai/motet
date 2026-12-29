# Motet - Agent Instructions (public release)

This repository is a public release of Motet. See `PUBLIC_RELEASE.md` for the
release version and `LICENSE` for which license covers each folder.

## Architecture (start here)

For architecture questions, read `docs/architecture/current/README.md` first, then
**only the one chapter you need**. That tree is the runtime contract: topology,
names, paths, and invariants. Do not glob the folder.

Developer onboarding (`docs/developer_onboarding/`) is the product surface: how to
build bundles, call APIs, and operate the stack.

## Writing tools and agent prompts

- A tool's description is all the model sees when it picks the tool. Say what the
  tool does, when to use it ("Use when ..."), when not to or what to use instead
  ("Do not use ..."), and what it returns ("Returns ..."). Give every schema field
  a `Field(description=...)`.
- Name other tools by their canonical names (`core.tools_search`,
  `my-bundle.lookup`, `mcp.github.list_issues`) in descriptions and in an agent's
  `system_prompt`. Motet shows the model each known tool name the way its tool list
  does (`core__tools_search`). A quoted name stays as written, for an argument value.
- Text a tool returns reaches the model as written. To name a tool there, use
  `model_tool_name("my-bundle.lookup")` from `motet_sdk`.
- `motet bundle lint` warns on a tool description that misses this. Details:
  `docs/developer_onboarding/your-first-bundle.md` and
  `docs/architecture/current/tools.md`.

## Tests

- Unit tests run locally: `pytest tests/unit/`
- Integration, API, and E2E tests require the Docker stack:
  `docker-compose -f tests/docker-compose.test.yml run --rm test-runner`

## Boundaries

- Licenses differ by folder. The SDK (`motet-sdk/`), the client packages and their
  sample app are Apache 2.0, the published docs are CC BY 4.0, and the runtime
  (`motet/`) and everything else are FSL-1.1-ALv2, which allows any use but a
  competing one. `LICENSE` has the full map; moving code between folders can
  change its license.
- Unsolicited pull requests are not accepted; extend Motet with a bundle instead
  (`docs/developer_onboarding/your-first-bundle.md`).
