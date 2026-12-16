# The bundle loop

A bundle is a directory with a `manifest.yaml`: commands, tools and event handlers (`tools`), a set of skills (`skills`), agents, workflows and surfaces (`app`), or one MCP server (`mcp`, published only by the platform). Steps 1 to 5 need Docker and no stack. Steps 6 to 8 talk to a stack.

## 1. Scaffold

```bash
motet bundle init my-bundle                 # tools bundle: manifest with permissions, config/exec.yaml,
                                            # worker/requirements.txt, an example command and tool, tests/
motet bundle init my-skills --type skills   # or --type app / --type mcp
motet bundle init my-bundle --namespace acme_tools -d "Short description"
cd my-bundle
```

Bundle names are lowercase letters, digits and hyphens. Every name in the bundle is under its namespace, which defaults to the bundle's name. Bundle code imports from `motet_sdk` only. Commands use `@motet.command`, tools use `@motet.tool(description=...)`, and both take a `MotetContext`. Run `motet docs get sdk-reference` for the SDK.

## 2. Lint

```bash
motet bundle lint . --json
```

This is the platform's linter, the same checks `deploy validate` makes, plus the SDK's contract: the manifest schema and name, names imported from `motet_sdk`, and a description on every `@motet.tool`. The report has `"ok": true|false` and `errors`, each with `file`, `line`, `severity` and `message`. Exit 1 when it fails.

## 3. Check the way publish will

```bash
motet bundle check . --json
motet bundle check . --no-build --json      # lint and permissions only (fast)
motet bundle check . --platform linux/amd64 --json
```

This runs lint, the manifest's permissions, and, for a tools bundle, builds the image as publish builds it, runs describe inside it and computes the content key. A TypeScript bundle also gets `tsc --noEmit` when it has a `tsconfig.json`. The report has `"ok"` and one entry per step (`name`, `ok`, plus `error` or `problems` on a failed step). Exit 1 when any step fails. Fix what the first failed step names, then run it again.

## 4. Run one call locally

```bash
motet bundle run my_command . --data '{"name": "Ada"}' --json
motet bundle run my_tool . --tool --data-file input.json --json
motet bundle run my_command . --fresh --json          # start from empty state
motet bundle run my_command . --in-process --json     # this interpreter: fast, no image, no sandbox
motet bundle run my_command . --stub other.command=answer.json --json
```

The call runs in the bundle's image the way a seat runs it: no network but the egress proxy, read-only, with limits. A local stand-in answers every `motet.*` call from fakes and applies the manifest's permissions. State persists in `.motet/state.json` unless `--fresh` is set. Models answer with a deterministic stub. `--models key` uses the person's `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` and spends their money, so ask first.

The JSON report has:

- `result`: `{"name", "kind", "ok", "data", "error", "seconds"}`. `data` is the command's return value.
- `error` (and `hint`) when the bundle could not build or load.
- `violations`: calls the manifest's permissions refused.

Exit 1 unless `result.ok` is true with no `error` and no `violations`.

## 5. Run the bundle's tests

```bash
motet bundle test . --json
motet bundle test . -k my_command -x        # arguments after PATH go to pytest
motet bundle test . --network --json        # give the tests a network (default: none)
```

pytest runs inside the bundle's image, as nobody, read-only, with no network. The tests can import the SDK's test doubles (`MockMotetContext`, `LocalRuntime`). The exit code is pytest's, so `1` means tests failed and `2` means the image did not build or the run was interrupted. The JSON summary has `ok`, `exit_code`, `summary` (counts and failed tests from pytest's report) and, on a build failure, `error` and `details`.

A TypeScript bundle (runtime `node26`) uses the same `check`, `run` and `test`. `test` runs `npm test` with its dev dependencies. Without Python, `uv tool install "motet-sdk[cli]"` installs this CLI with its own Python.

## 6. Publish to a stack

Ask the person before publishing.

```bash
motet deploy validate . --json              # the platform's linter on the stack (no publish)
motet deploy dir-deploy . --json            # zip this directory and publish it
motet deploy git-deploy --repo-url https://github.com/org/repo --branch main --path bundles/my-bundle
```

`dir-deploy --json` names the published content version as `bundle_version`. A refused or failed publish exits 1 with the platform's reason. A vendor makes a version installable by other tenants with `--available-to TENANT` (repeatable, or `'*'` for every tenant).

## 7. Install for a tenant

```bash
motet deploy install my-bundle --version <bundle_version> --json
motet deploy install my-bundle --tenant-id acme --json      # newest version when --version is omitted
motet deploy list --json
motet deploy history my-bundle --json
```

A refused install (no such version, not offered to the tenant, two publishers offer the name so `--publisher` is needed) or a failed one (its workers did not load it) exits 1 with the reason. `deploy rollback my-bundle --version V --yes` and `deploy undeploy my-bundle --tenant-id T --yes` change a live install. Confirm with the person before running either.

## 8. Call it on the stack

```bash
motet command list --bundle-id my-bundle --json
motet command info my-bundle.hello --json
motet command run my-bundle.hello --data '{"name": "Ada"}' --json     # the command's data is at .result.data
motet logs --since 15m --source bundle --json                         # the bundle's own output
motet audit list --command-type my-bundle.hello --status failed --json
```

A command that raised exits 1 with `kind: "api"` and `details.code` set to `command_failed`.

## Values an admin sets

A manifest's `secrets:` are set per installed bundle and never printed:

```bash
motet bundle secrets list my-bundle --json
motet bundle secrets set my-bundle API_KEY --from-file key.txt
motet bundle secrets clear my-bundle API_KEY
```

Don't put a secret on the command line where shell history keeps it. Use `--from-file`, or ask the person to set it.

## Fast iteration on the local stack

```bash
motet bundle hot-deploy .                   # copy into the stack's workers and keep watching
motet bundle hot-deploy . --no-watch --lint
```

`hot-deploy` is for development only. It runs until it is stopped unless `--no-watch` is set, so run it in the background or with `--no-watch`.
