# create-motet-bundle

Scaffolds a Motet bundle written in TypeScript:

```bash
npm create motet-bundle shop -- --namespace shop --description "Shop tools"
```

It writes a `tools` bundle on the `node26` runtime, then runs `npm install` to write the `package-lock.json` publish installs from:

| Path | What it is |
|---|---|
| `manifest.yaml` | `type: tools`, the namespace, and an empty `permissions` block |
| `config/exec.yaml` | `runtime: node26` and `worker_lockfile_path: package-lock.json` |
| `package.json` | `"type": "module"`, `@motet/sdk` and `zod`, TypeScript and the Node types as dev dependencies, `test` and `typecheck` scripts |
| `tsconfig.json` | Erasable syntax only, so publish can strip the types |
| `commands/hello.ts`, `tools/shout.ts` | A command and a tool to replace |
| `commands/research.ts` | A resumable command whose waits suspend, with the `catch` that rethrows `CallSuspended` |
| `tests/bundle.test.ts` | Their tests under `node --test`, `runResumeCheck` among them |

The bundle passes `motet bundle check`, `run` and `test` unchanged. The `motet` CLI is in the Python SDK: `uv tool install "motet-sdk[cli]"` installs it with its own Python, or `pip install "motet-sdk[cli]"` where you have Python 3.11 or later.

Options: `--namespace NS` (default: the folder's name), `--name NAME`, `--description TEXT`, `--sdk PATH` (a folder holding `@motet/sdk`, as a `file:` dependency, for a checkout), `--no-install`.

To work on the SDK itself, run it from a checkout:

```bash
node motet-sdk/npm/create-motet-bundle/index.mjs shop --sdk motet-sdk/typescript
```

`npm test` here runs the package's own tests.
