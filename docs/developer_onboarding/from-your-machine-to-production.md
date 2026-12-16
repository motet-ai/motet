# From your machine to production

This page takes one bundle from an empty directory to production on a Motet platform, the way an engineering team ships bundles from laptops and CI. Each step says what it proves and what it does not, so you know which checks have run when you reach the next one. Everything before **Publish** needs Docker and the SDK (`pip install "motet-sdk[cli]"`), and no platform.

```mermaid
flowchart LR
    A[init] --> B[run --in-process]
    B --> C[run]
    C --> D[test]
    D --> E[check]
    E --> F[CI: check + test]
    F --> G[publish]
    G --> H[install to staging]
    H --> I{gate}
    I --> J[install to production]
    J -.-> K[take a version back]
```

## 1. Create the bundle

```bash
motet bundle init sales
cd sales
```

The scaffold is a hosted bundle with an example command (`hello`, which the steps below call), an example tool (`shout`) and tests. Add commands under `commands/` and tools under `tools/` ([Your first bundle](./your-first-bundle.md)). Name what your code reaches beyond its own parts under `permissions` in `manifest.yaml` ([Permissions, credentials and identity in a bundle](./sdk-permissions-and-credentials.md#permissions)). The bundle is hosted because it has code: it runs in its own bundle process on its own seat, on the runtime `config/exec.yaml` names (`python3.14`) with the packages of its own image: the SDK, the SDK's dependencies and what `worker_requirements_path` names (`worker/requirements.txt`, which may hold only a comment). A bundle without code is an `app` or `skills` package, which a tenant may publish too ([Bundle scoping and visibility](./bundle-scoping-and-visibility.md)). A bundle whose skills run scripts also names the stack those scripts need in `config/exec.yaml` (`base_image_stack`, and `requirements_path` for their packages); publish builds the exec image the bundle's [workspaces](./workspaces.md) run.

**Proves:** nothing yet.

## 2. The inner loop: one call, in your interpreter

```bash
motet bundle run hello . --in-process --data '{"name": "Ada"}'
```

Your command runs in this Python, with a context whose every call (`motet.state`, `motet.memory`, `motet.do`, `motet.tools.execute`, ...) reaches the SDK's local runtime stand-in. It answers from local fakes, refuses what your manifest does not name with the message a seat gives, and prints every call your code made. State persists in `.motet/state.json` between runs; `--fresh` starts empty. Model calls get a deterministic stub (`--models key` uses your `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`; it is refused under `CI`). Another bundle's command, a `core.*` command, an agent or a workflow is refused as a seat would unless you answer it with `--stub NAME=answer.json`. The vault reads `.motet/vault.json`.

**Proves:** your code's logic against the platform's interface, and your permissions. **Does not prove:** that it runs in its image, under the seat's sandbox, with its packages.

## 3. The same call, as a seat runs it

```bash
motet bundle run hello . --data '{"name": "Ada"}'
```

The bundle's image is built exactly as publish builds it (cached after the first time), and the call runs in two containers the way a Docker seat runs it: the stand-in, and your bundle process as `nobody`, read-only, with the seat's memory and process limits and no network except the egress proxy, which reaches public addresses only.

**Proves:** the image's packages import and work; your code survives the sandbox (no writes outside `/tmp`, no raw sockets, HTTP(S) only through the proxy, no private addresses). **Does not prove:** anything about real tenant data, other bundles, or the platform's models.

## 4. Your tests, in the image

Write tests in the bundle's `tests/` with `MockMotetContext` for a single function, or `LocalRuntime` for a command as a seat runs it:

```python
from pathlib import Path

from motet_sdk.testing import LocalRuntime

BUNDLE = Path(__file__).resolve().parents[1]


def test_hello_answers_and_needs_nothing_it_does_not_declare():
    with LocalRuntime(BUNDLE, launcher="in-process", fresh=True) as rt:
        run = rt.call("hello", {"name": "Ada"})
    assert run.ok and run.data["greeting"] == "Hello, Ada!"
    assert run.refusals == []
```

```bash
motet bundle test .            # options before PATH; anything after PATH goes to pytest
motet bundle test . -k hello -x
```

The tests run inside the bundle's image (plus pytest, and `tests/requirements.txt` if you have one), as `nobody`, read-only, with no network unless `--network`.

**Proves:** your tests pass with exactly the packages a seat gives the bundle.

## 5. Everything publish would refuse

```bash
motet bundle check .
```

The platform's linter and the SDK's contract (the manifest schema and name, every name imported from `motet_sdk`, `@motet.tool` with a description), the `permissions` block, that the bundle is hosted (a bundle that is not fails here; the platform's own bundles pass `--platform-bundle`), the image built as publish builds it (your requirements resolved together with the SDK for the runtime's interpreter, hash-pinned, wheels only, the vulnerability audit, the SBOM), describe inside the image (each command's and tool's input fields), and the **content key**: a hash of its requirements, the SDK, the runtime's base and the build tooling. Publishing a bundle whose key the platform already has reuses that image instead of building it, so your bundles that ask for the same packages run on one image.

**Proves:** publish will accept the bundle. **Does not prove:** what only a real stack has (tenant data, the vault, other bundles, the platform's models). That is the next step's job.

## 6. CI

[`motet-sdk/examples/ci/bundle-pipeline.yml`](../../motet-sdk/examples/ci/bundle-pipeline.yml) is a worked GitHub Actions pipeline: `bundle check --json` and `bundle test` on every push, then publish, install to staging, a manual gate, install to production. Every command exits non-zero on failure, and `--json` gives machine-readable output. Run CI's builds with `--platform linux/amd64`, the platform's architecture, so its content key is the platform's.

Publishing needs a token: a service account of the tenant you publish from, in `MOTET_SERVICE_ACCOUNT_TOKEN`. A service account deploys for its own tenant without an admin role, so give it none. A tenant admin of `acme-build` mints it; it gets the `deploy` scope (the deploy routes only, nothing else) and lives 90 days, so replace the CI secret before then (`--expires-days`, 365 at most):

```bash
motet service-account create --name ci --tenant acme-build
```

## 7. Publish

```bash
motet deploy dir-deploy . --available-to acme-staging --available-to acme-prod --json
```

The answer names the published content version (`bundle_version`). A publish the platform refuses (lint, an `--available-to` organization that does not exist, a bundle with code on a stack that does not host bundles) or that fails exits non-zero with the reason, `--json` included, so the pipeline stops there. The platform lints and builds the image again (or reuses the pin when the content key matches), describes the bundle in it, and stores the package in your registry, offered to the tenants named.

**Proves:** the platform accepted this version, and its image is pinned.

## 8. Staging, the gate, production

```bash
motet deploy install sales --version <bundle_version> --publisher acme-build --tenant-id acme-staging --json
# ...the gate: your checks against staging, a person's approval...
motet deploy install sales --version <bundle_version> --publisher acme-build --tenant-id acme-prod --json
```

Installing a version by its content version puts the same code and the same image pin in each tenant. An install the platform refuses (no such version, a version not offered to that tenant, another publisher's package under the name) or that fails exits non-zero with the reason, so the pipeline stops there. The Manage install screen shows, for each version, whether its dependencies are the ones the tenant already runs ("dependencies unchanged" for a code-only release) and its latest vulnerability audit.

**Proves:** staging ran the exact bytes production gets.

## 9. After production

The platform audits every pinned image's dependencies again every day. A new fixable HIGH or CRITICAL finding is shown on the version in the install screen, and your tenant is told (a `bundle_audit_findings` event). Nothing is withdrawn for you: publish a fixed version (raise the dependency and go through the same steps), or withdraw the version (`motet deploy withdraw`).

## 10. Take a version back

A tenant runs one version of a bundle, and keeps the history of the ones it ran. To put an earlier one back:

```bash
motet deploy history sales --tenant-id acme-prod
motet deploy rollback sales --version <bundle_version> --tenant-id acme-prod --yes
```

In Manage it is **Roll back** on the package's row, which offers the versions that tenant ran before.

## What each step proves

| Step | Command | Proves | Needs |
|---|---|---|---|
| Inner loop | `bundle run --in-process` | logic, permissions, the interface | Python |
| As a seat | `bundle run` | the image, the sandbox, the egress rule | Docker |
| Tests | `bundle test` | your tests with the seat's packages | Docker |
| Publish gate | `bundle check` | publish will accept it; the content key | Docker |
| Publish | `deploy dir-deploy` | the platform accepted and pinned it | a platform token |
| Promotion | `deploy install --version` | the same bytes and image in each tenant | a token per tenant |
| Back | `deploy rollback --version` | nothing new: it restores a version the tenant already ran | a token for that tenant |

A local pass says which checks ran against fakes; a publish to a real stack stays the last check.
