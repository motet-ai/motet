# Bundle Lifecycle (`motet/core/bundles/`)

Everything that happens to a bundle between "someone pushed code" and "a worker
can run it": fetch, validate, publish, install, propagate, hot deploy, roll back,
undeploy, the workers' sync, and OCI image build for exec artifacts.

| Module | Runs on | Responsibility |
|--------|---------|----------------|
| `deploy.py` | deployer worker (the `platform` component) | The deploy pipeline: validate → publish → the workers converge, plus rollback/undeploy/propagate |
| `deploy_models.py` | deployer, API | The deploy commands' data models, `BundleTargeting`, `BundleDeployStatus`, `BundleDeployError` and the size and reserved-name limits |
| `skills_import.py` | deployer worker | `core.import_skills_bundle`: Agent Skills folders from a git repository or a zip archive as a skills bundle (`motet_sdk.skills_import`); a preview with lint findings and a `source_digest`, then a publish of the same source through the upload path |
| `bundle_git.py` | deployer worker | Reads a bundle's source from git for validate and deploy: ref → commit and tree SHA, the shallow-clone fetch at the ref (`file://` repos for a platform admin), the repo token from the caller's own vault, sent as an https-scoped header, and the source fingerprint. A tenant admin's fetch (`tenant_repo_rules`) takes a public https URL only, pinned to the addresses it checked, with no redirects or proxy |
| `bundle_manifest.py` | deployer, workers (local load), lint | A bundle's manifest and its `name` check, the agent configs and surfaces it declares, and setting those surfaces in each owner's catalog as `<bundle>.<id>` (publish, hot deploy and propagate; undeploy removes them; never a worker's load) |
| `base_check.py` | platform service (`python -m motet.core.bundles.base_check`) | Every installed hosted package described the way a Firecracker seat on new goldens loads it: its stored files and its own image's packages (which hold its SDK) on its runtime's deployed base, found beside the `bundle-base` ref (`bundle-base:py3.14-<tag>`, `bundle-base-node:<tag>`, `bundle-base-node:26-<tag>`); each failure reported with who runs it. The check before new goldens are cut; `--use-record` skips it (waking no tenant) when the digest of its inputs matches the last passed check, `--force` runs it anyway |
| `rebuild.py` | platform service (`python -m motet.core.bundles.rebuild`) | The operator's rebuild of every installed hosted version on the running release's runtimes: each version's stored package through publish's steps (the publishable check, lint, the image build on its runtime's base with the release's SDK, the audit, describe) as its publisher, once however many owners run it, with every install kept on the result. A package that names no runtime, or one the release runs, keeps its content version and gets the new pin in every registry that holds it; one that names a runtime the release does not run needs its publisher unless `--runtime-map OLD=NEW` rewrites its `config/exec.yaml`, which publishes the changed package as a new version and moves each install to it. A version already on the release's content key is skipped, a failed one keeps its records and installs, `--dry-run` builds and describes and writes nothing; `--publisher` and `--bundle` narrow it. One `BUNDLE_REBUILD {json}` line; exit 0, 1 (a version failed) or 2 (could not run) |
| `bundle_artifact.py` | deployer, workers | The package format: a bundle's files packed into an in-memory tar.gz, read back or extracted (unsafe paths and path-prefix conflicts skipped), and an uploaded zip read into a file set |
| `bundle_registry_ops.py` | deployer, platform (seat start), API | What a deploy does to the registries: the publisher and who may install, the refusals (another publisher's install under the name, a withdrawn version, a name another source owns), installing a published version for its owners (a platform publish to no tenant is a shared install every tenant follows), `ensure_shared_installs`, and the install and history reads |
| `bundle_catalog.py` | deployer, API, workers | A package's content catalog: command, tool and handler names, workflows, agents, surfaces, MCP servers, model ids, skills, `exec`, `permissions` and `depends_on`, read by AST and YAML without importing the bundle (publish replaces the code's part with the bundle's describe); catalog storage and the reads every listing uses |
| `bundle_converge.py` | deployer worker | How a deploy waits for the workers: advance the owners' generations and send the registry-changed notice, wait for the live targeted workers' reports (resent every 5 s, `MOTET_BUNDLE_CONVERGE_TIMEOUT_SECONDS`), sort them into acked, failed and pending; which live workers a targeting selects |
| `bundle_lint.py` | deployer (called from validate) | AST / policy lint for bundle sources (issue #158); re-exported from `deploy`. Holds `@motet.tool` to the model-facing description standard (`motet_sdk.tool_description`): warnings for a description without when / when-not / returns, an undescribed schema field, or a tool named in wire form (`core__x`) instead of its canonical name; an error for a tool with no description. A tools bundle's `permissions.entries` scopes are held to a skills bundle's credential's rule (`_lint_entry_scopes`), a skills bundle's secret delivered inside the sandbox (`delivery: env | file`) is a warning (`_lint_delivered`) and `delivery` on a credential that names a person's entry an error, and a warning flags a person's Lockbox entry, or its value, that reaches a command's or tool's result, an event or a log line within one function (`_lint_lockbox_flow`, `lint_lockbox_flow.py`) |
| `bundle_reload.py` | AI workers | The worker's sync: converge on the installs and report. A worker never imports bundle code: the bundle's own seat runs it in the bundle process, every other worker registers its commands and tools as proxies |
| `bundle_image_build.py` | deployer worker | OCI image builds: the exec image skill workspaces run and a hosted bundle's worker image (the SDK's recipe in `motet_sdk.bundle_build`, the one `motet bundle check` builds), both resolved hash-pinned and wheels only, pip-audited, with an SBOM, pinned by digest; a Python runtime's worker image on its interpreter-only base (`bundle-base:py3.14-<tag>`), holding the release's SDK (packed from the platform's own, never an index's), its dependencies and the bundle's requirements, keyed without a bundle so bundles with one requirement set share a pin; a Node runtime's worker image on its runtime's `bundle-base-node` (`bundle-base-node:26-<tag>` for `node26`; its lockfile through `npm ci --ignore-scripts`, the release's `@motet/sdk` frozen in, an OSV npm audit); a worker or exec image whose content key is in the publisher's image index is reused, not built |
| `reaudit.py` | platform worker (`imf.bundles.reaudit`) | The scheduled re-audit of every publisher's pinned hosted bundle images, exec images (requirements and skill scripts' packages, each finding naming what installs it) and MCP servers built from a PyPI or npm package, against OSV (each in its own ecosystem): findings recorded on the image index entry, the publisher told of new fixable HIGH/CRITICAL ones, entries no version names dropped; `osv_audit` is also the audit a package build runs before its image is pushed |
| `credential_space.py` | AI workers, API, deployer | A bundle's credential space in a tenant's vault (`bundle:{bundle}:…`, ids from `motet_sdk.bundle_credentials`): the secrets its manifest on this worker declares (`is_required_secret`, which `motet.vault` asks before answering `BundleSecretMissing`), each declared secret's status and whether the bundle needs setup, an admin's set and clear (audit rows, never the value), the space's rows for the Vault page and their remove, the delete on uninstall, and a skills bundle's secret values for one workspace request (`upstream_values` for the proxy's headers, `delivered_values` for one exec's `delivery: env | file`) |
| `exec_approval.py` | API, deployer, AI workers | What an install of a bundle runs with, as its admin approved it (a tools bundle's declared hosts for its code, `version_code_network`, held like a skills bundle's network when a version reaches more). A skills bundle's: the network policy of the version it names (`config/exec.yaml` `network` through `motet_sdk.exec_config`, else `none` from another publisher and `open` from the tenant's own), its credentials (`credentials`: a bundle secret's upstream, a bundle secret delivered inside the sandbox, whose view carries `receives_secret`, or one that names each person's Lockbox entry, whose hosts join the policy and whose view carries its service's title and the hosts it adds) and its workspace size class, for the install screen, the follow-latest upgrade (`held_back_by`: a version that widens the network, raises the size or adds or changes a credential waits for the admin) and a skill's activation |
| `seat_settings.py` | API, deployer, seat backends | A package's seats for one organization: `effective_seat_size` and `effective_seat_count` (the install's choice, `InstallRecord.seats`, at or above the version's `resources.min_size` and up to its `max_seats`, else the type's default), `settings_problem` (what install and `core.set_bundle_seats` refuse) and `plan_caps` (the domain record's `max_size_class` / `max_package_seats`, else the tier's `MOTET_PLAN_MAX_SIZE_CLASS` / `MOTET_PLAN_MAX_PACKAGE_SEATS`, else `large` and 4), with `plan_tiers`, `tier_plan` and `plan_values` (the tiers the plan settings name, what one gives, an organization's plan as it applies) for the operator's plan editor; every reader of a seat's class calls it; `installed_seat_count` is how many seats an install of a tools package runs (the bundle seat ensure starts that many) |
| `permissions.py` | AI workers, deployer (lint, catalog) | Applies what a bundle's code may reach through `MotetContext` on a worker: the policy is `motet_sdk.permissions` (the manifest's `permissions` block, names with globs, levels; `depends_on` covers another bundle's parts); this module supplies the running bundle and the block its manifest on this worker declares, and raises or logs, for the context helpers (`require`, `require_tool` for `motet.tools.execute`: the tool and each area a core tool reaches, and the tools bundle code never runs refused in every mode) and composition's child commands (`require_command`) |
| `run_as.py` | AI workers, deployer (lint) | The service principals a bundle's code may act as: its manifest's `run_as` entries, inside the bundle's own namespace |
| `event_handlers.py` | bundle seats | `run_handler`, which `core.event_handler_invoke` calls to run a delivered batch as the bundle's code in its bundle process (`@motet.on` handlers live there) |
| `bundle_registry.py` | deployer, API, workers | A bundle registry per owner (a tenant, or the platform): package versions with their bytes in the artifact store, installs, history, and the image index (hosted bundle pins by content key, with their latest audit). A seat fetches its packages from the API in one batch, largest first; the API reads the record on every request and keeps the checked bytes it served in memory for a while |
| `bundle_record.py` | deployer, API | The registries' record in Postgres (schema `catalog`): one transaction per owner write, holding the owner's revision lock, and the owner's whole state for the projection. Every row's owner is a tenant by foreign key (`ON DELETE CASCADE`), so a write for any other owner raises `BundleOwnerUnknown` and a tenant row's delete takes its registry |
| `bundle_projection.py` | deployer, platform worker | Projects an owner's record into Valkey at its revision (the keys every reader uses) and rebuilds owners Valkey lost (`imf.catalog.project`) |
| `registry_views.py` | deployer, workers, API | Which registries a process reads and a deploy installs into; an install as the entry and catalog the loaders and listings read |
| `dependencies.py` | deployer, API | What `depends_on` means for an organization's installs: the dependencies it does not run (`missing_dependencies`, on the listings), the installed packages that depend on one (`dependents`, `removal_set`), what an install with `with_dependencies` adds (`dependency_plan`), and the dependency versions a new version records at publish (`depends_on_versions`) |
| `disk_retention.py` | platform worker | The bundle disks in use: every disk a package version in any owner's registry or a pinned image stack names, written hourly to the runtime bucket (`retention/bundle-disks.json`) for the Firecracker host's bucket retention (`imf.seats.bundle_disks`) |
| `registry_images.py` | deployer, platform worker | The stack's own build registry: removes the images nothing has named for 7 days (`remove_unused_images`, `imf.bundles.registry_images`, daily) and keeps pushes and that clean-up apart (`guarded_push`) |
| `hosting.py` | router, workers, deploy | Hosted bundles: the `bundle:<id>` component and which call belongs to it (`bundle_of_call`, the installed bundle that serves the name), `MOTET_WORKER_BUNDLE_ID`, and the load mode (`bundle_load_mode`: `seat` on the bundle's own seat, else `declarative`), and the runtime a hosted version runs on (`version_runtime`) |
| `bundle_names.py` | router, workers, API, deploy | Which installed bundle serves a qualified name (`serving_bundle`), from the tenant's installed catalogs, cached per tenant; routing, permissions, offload and descriptors call it |
| `namespaces.py` | deployer, API | Who holds a namespace (read from what publishers published), the publish and install checks (first publish claims it, names unique across it, no install into a tenant that uses it for another publisher's bundles), and a tenant's namespaces for the API and Manage |
| `hosted_proxies.py` | standard workers, bundle workers | Commands and tools registered from descriptors on a worker that does not run their code |
| `installed_commands.py` | platform worker (`core.schedule`, schedule fires) | A tenant's installed bundle's commands from its install record and version catalog, and a proxy for one the process does not hold |
| `tenant_proxies.py` | bundle workers | Proxies for the commands and tools of the tenant's other bundles, from the tenant's discovery catalog |
| `bundle_discovery.py` | deployer worker, standard workers | A bundle's source (`bundle:<id>`) in a discovery catalog, written by the platform alone through `publish_version`: the per-catalog marker, the per-bundle lock, the install check that keeps an older version out, publish and withdraw; a worker adopts the catalog on the `discovery` notice |
| `mcp_discovery.py` | deployer worker, platform worker | An installed MCP server's entries in its organization's catalog: the list its workers register (the installed list without the tools turned off, or the organization's view of the running server held to its review), asked by `publish_version`; `sync_server` writes one server's source again when that list changes |
| `catalog_descriptors.py` | deployer worker | A version's discovery descriptors built from its catalog and files, with no worker: a hosted bundle's describe output, each workflow namespaced as a worker registers it, one `skill` descriptor per `SKILL.md` (id, name, description); a version with code and no describe output is refused |
| `process/` | bundle seats, deployer (describe) | The bundle process: the JSON-RPC session over the seat's socket (`session.py`), the upcall servicer with the permission policy at the boundary (`servicer.py`, asking `motet_sdk.permissions.upcall_refusal`; it serves `lockbox.use`, a person's Lockbox entry, only while the seat's proxy holds the process to its declared hosts, builds the card a tool call is answered with when the entry gave no value (for `needs_scopes`, the Reconnect that asks for the missing scopes), and scrubs every upcall and notification of the values the seat served to the process, `motet_sdk.process.served`), the launchers (`launcher.py`: bubblewrap in a Firecracker guest, attach on Docker, plain; the host by the bundle's runtime, Python or the bundle's own TypeScript host on the platform's Node), the process manager (`manager.py`: ready against the served interface versions, describe, calls, hooks, cancel, restart, quiesce and reopen, reload), forwarding stubs from describe (`registration.py`) and the egress proxy (`egress.py`, the SDK's with the runtime's log lines, held to the hosts the bundle's `config/exec.yaml` declares when it declares any: `manager.bundle_network`); the deployer runs describe inside the built image with `motet_sdk.bundle_build.describe` (`deploy._describe_hosted`) |

These are distributed commands, but they don't sequence turns, gather, or
dispatch — bundle lifecycle is its own concern, with its own operational
story, so it has its own package.

## Importing

This package re-exports nothing; import the submodule you need:

```python
from motet.core.bundles.deploy import deploy_bundle
from motet.core.bundles.deploy_models import DeployBundleData
from motet.core.bundles.bundle_reload import sync_installs, start_bundle_sync
```

`deploy` alone pulls in skills, agents, and the scheduling manager, so keeping
`__init__.py` empty of re-exports keeps the cheap submodules cheap.

## Registration

`@motet.command` registers a command when its module is imported, and
these modules are listed in `COMMAND_MODULES` in
`motet/core/commands/command_modules.py`, which
`DistributedCommand._ensure_commands_registered` imports one module at a time.

**Adding a new command module here means adding it to that list.** Skipping it
means workers reject the command type at runtime with "Unknown command type",
and no unit test will catch it.

Custom commands, tools, workflows, and config are deployed as **bundles** from git (or uploaded zip). Bundle deploy is the only supported path.

## Targeting

A bundle has one type (`tools`, `skills`, `mcp` or `app`) and a namespace its names live under. A `tools` bundle (command or tool modules, or `config/exec.yaml` `worker_requirements_path`) is hosted, whoever publishes it; catalog extraction records it as `hosted` (`hosting.catalog_is_hosted`), and a hosted Python bundle that declares no requirements gets an image with the SDK and its dependencies alone, which every such bundle of the publisher shares. Its version records the runtime its bundle process runs on as `exec.runtime` (`config/exec.yaml` `runtime:`, `python3.14` when it names none, or `node26` for a TypeScript bundle; `hosting.version_runtime`), which the package listing shows per version with the SDK version and interface version describe recorded at publish (`sdk_version`, `interface_version`, `hosting.version_process`; None when not recorded). A `node26` bundle names its npm lockfile (`worker_lockfile_path`), and publish stores its package with the TypeScript stripped to JavaScript (`deploy._strip_node_package`). A `skills` or `app` bundle loads on standard workers. Every publisher publishes every type: publish, validate, upload, hot deploy, install and rollback refuse a `tools` bundle on a stack with `MOTET_BUNDLE_HOSTING_ENABLED` off, a tenant's `skills` or `app` bundle where standard workers serve several tenants, and `mcp` bundles, before anything is built or stored; and a worker's sync refuses to import another publisher's code and reports a failed load. A hosted bundle installs for the tenants it names, or, published by the platform naming none, as a shared install: no seat starts at publish, and each tenant's seat is woken on first use. Its bundle worker (`MOTET_WORKER_BUNDLE_ID`, a bundle seat) loads only its config and runs its commands and tools in the seat's bundle process (`process/`), registering what the process describes as forwarding stubs; it loads no other bundle. Standard workers register its commands and tools from the descriptors publish stored in the catalog as `hosted_descriptors`, without fetching its package, which come from the bundle's own `describe` run inside its built image, so they are there before any worker syncs. Each `<id>.<name>` command and tool call belongs to the `bundle:<id>` component, decided by the name (`hosting.bundle_of_call`), and the router sends it only to the bundle seat that serves it.

Deploys carry targeting (`tenant_ids`, `project_ids`, `worker_ids`). Enforcement
is two-sided: the deploy resolves the live workers (`bundle_converge._resolve_live_targeted_workers`) it waits for against their
tenant assignments (a tenant-targeted bundle never lands on platform workers,
and only on that tenant's workers when the fleet has assignments), and each
worker gates its own loads via `worker_may_load_bundle` in `bundle_reload.py`:
its sync skips a bundle it is not targeted for. Both checks fail closed: a worker
that cannot read its assignment loads no bundle, and a bundle whose targeting
cannot be parsed is not loaded (never treated as untargeted).

### Workers converge on installs

No command carries a bundle to a worker. A deploy writes the install into each
owner's registry, advances the owner's generation (`{owner}:bundle_registry:gen`)
and publishes `bundle_registry_changed` on the owner's event channel
(`bundle_converge._notify`). Each worker syncs itself (`bundle_reload.sync_installs`) at
its start, at a claim, at a seat's resume (one read per registry when nothing
moved), on a notice for a registry it reads (`BundleRegistryObserver`) and on a
poll (`MOTET_BUNDLE_SYNC_POLL_SECONDS`, default 60) that syncs when a generation
moved or a bundle this worker failed to load is waiting to be tried again: it loads
what is installed and not held at that version (a standard worker takes a `tools`,
`mcp` or `skills` bundle from the catalog read with the install, without its package:
proxies from a `tools` bundle's descriptors, nothing of an `mcp` bundle, a `skills`
bundle's skills with their files fetched on first read; only `app` packages are
fetched at a claim; `tools` bundles load first, then `mcp` and `skills`, then `app`
bundles, so the commands an app's agents name as turn hooks are registered), drops what is held and no longer
installed, refreshes a bundle worker's proxies for the tenant's other bundles,
and writes its report row (`{owner}:bundle_registry:loaded:{worker}`, the one row
of a tenant's registry a seat may write) with the generation it reached and, per
bundle, what it registered, or the error of a failed load.

The deploy waits for the live targeted workers to report
(`bundle_converge._converge`, `MOTET_BUNDLE_CONVERGE_TIMEOUT_SECONDS`, default 60),
sending the notice again every 5 s while one is still expected. A
worker that reports the version is `acked`; one that reports another version or
a failed load is `failed`; one that does not report in time is `pending` and
converges on its own later. The deploy publishes the bundle's discovery
source in every installing owner's catalog, built from the version's catalog
and files (`catalog_descriptors.py`: the bundle's describe output, its
workflows and its skills), live worker or not; a catalog it could
not write is named in `discovery_failed` and makes the deploy `degraded`, and
`core.propagate_bundle` writes it again. Then it sends one more notice so the
tenants' workers adopt the catalog and bundle workers take the bundle's
proxies. A tenant first given a shared install as its seat starts gets its
discovery entries from a `core.propagate_bundle` sent without waiting.
`views.worker_state` reads the live workers' reports.

### Deploy pipeline (deployer worker)

Commands in `deploy.py` belong to the `platform` component and run on the **deployer worker** (a platform worker):

| Command | Responsibility |
|--------|----------------|
| `core.deploy_bundle` | Orchestrates validate → publish → wait for the targeted workers |
| `core.validate_bundle` | Fetch from git + lint; streams `lint_file` / `lint_error` / `lint_complete` to task stream |
| `core.publish_bundle` | Write the package version into the publisher's registry; install it for the owners the targeting names; notify their workers and wait for the live ones to report it loaded |
| `core.propagate_bundle` | Write each owner's discovery entries for the version it has installed where they are missing, live workers or not, then have each owner's live workers converge on it again |
| `core.rollback_bundle` | Install a stored package version again, for the tenants named or for every owner |
| `core.install_bundle` | Install a publisher's published version (when none is named, its newest offered to the tenants) for tenants it is available to; the publisher is the one named, else the one the tenants run, else the one publisher that offers the name. A package its `depends_on` names that a tenant does not run refuses it; `with_dependencies` installs those first |
| `core.withdraw_bundle` | The platform withdraws a package version from its publisher's registry (a scanning finding): it is not published or installed again; tenants that run it keep running, marked `withdrawn` |
| `core.undeploy_bundle` | Uninstall for the tenants named or for every owner (or the owners that run one publisher's package): their workers drop the bundle on the notice; remove a hosted bundle's seats; cancel affected schedules. An installed package that depends on it refuses it; `with_dependents` uninstalls those too |

### The worker's sync (`bundle_reload.py`)

Run on **AI workers**, never dispatched:

| Function | Responsibility |
|--------|----------------|
| `sync_installs(reason)` | Converge on the installs of the registries this worker reads: take a bundle's tree from disk at the marked version (registered again without a fetch), from a hot install's path, or from the package in the entry's registry checked against its SHA-256; load its sections in the manifest's `load_order` (default config → skills → commands → tools → workflows; config brings the model spec, agents and surfaces), all-or-nothing per bundle, the previous tree put back on failure. A hosted bundle's bundle worker loads its config and starts the bundle process; standard workers skip its code and register its commands and tools as proxies. A standard worker takes `tools`, `mcp` and `skills` bundles from their catalogs without the package (`source: catalog` in the report; a skill's files are fetched the first time they are read), so a claim fetches only `app` packages. Drop what is no longer installed; refresh a bundle worker's proxies for the tenant's other bundles; report. After a start, claim or resume, run the loaded bundles' `on_wake` hooks |
| `start_bundle_sync()` | Register the `BundleRegistryObserver` and start the poll, once per process: it syncs when a generation moved or a load failed, and otherwise keeps this worker's report row standing |
| `schedule_sync(reason)` | Run a sync on its own thread; one runs at a time, and a notice during one runs another after it |

**MCP servers** are `mcp` bundles (`server.yaml`, one server). Publish pins the server's image, takes its tool list in a seat of its own in the publisher's listing tenant (`mcp_listing.py`) and stores both with the version. The platform writes each tenant's installed servers (`mcp_installs.py`, `{tenant}:mcp:installed`) beside the bundle name index, from the tenant's own installs (a tenant whose Valkey sleeps or is falling asleep is skipped, both left as they are), and tells the tenant's running workers what changed on `{tenant}:mcp:signals` (`announce_installed`); a worker registers each server's tools from its stored list. A bundle's `config/mcp.yaml` `services:` are refused by lint.


### Deploy API

All deployment is via **`/api/v1/deploy`** (see `interfaces/api/v1/deploy.py`):

- **POST /api/v1/deploy** — Deploy from git (repo_url, branch, path)
- **POST /api/v1/deploy** (multipart) — Upload zip and deploy
- **GET /api/v1/deploy** — List a tenant's installed bundles (its own and the platform's shared ones)
- **GET /api/v1/deploy/{bundle_id}/status** — A tenant's install of the bundle and its deploy status
- **POST /api/v1/deploy/validate** — Validate-only (git); SSE lint stream
- **POST /api/v1/deploy/validate-upload** — Validate-only (uploaded zip); SSE lint stream
- **POST /api/v1/deploy/{bundle_id}/propagate** — Have the owners' workers converge on their installed version again
- **POST /api/v1/deploy/{bundle_id}/rollback** — Rollback to a prior bundle_version
- **DELETE /api/v1/deploy/{bundle_id}** — Undeploy
- **GET /api/v1/deploy/{bundle_id}/history** — What happened to a bundle in a tenant's registry
- **GET /api/v1/deploy/{bundle_id}/package** — A seat fetches its tenant's package of a bundle (seat lease only)
- **GET /api/v1/deploy/packages** — The package versions a tenant may install from every publisher, the one it runs, and the publisher that blocks another's under the same name
- **POST /api/v1/deploy/{bundle_id}/install** — Install a publisher's published version for a tenant (`publisher` in the body when two offer the name)
- **POST /api/v1/deploy/{bundle_id}/withdraw** — The platform withdraws a package version from its publisher's registry

Who may deploy: an admin or a service account. An admin of the platform tenant acts for the tenant named (or every owner); an admin of a product tenant acts for its own tenant only. Every deploy command is built under the platform tenant, naming who asked.

Who publishes where: a package's identity is (publisher, name, version), the publisher being the registry the version was written into. A product tenant's admin publishes into its own registry, private to it unless the publish names who else may install (`available_to`: tenant ids, or `*` for every tenant; a tenant that does not exist is refused, naming it). A platform admin publishes into the platform's registry, or names any tenant as the `publisher` (a vendor). Two publishers may each have a `sales`; a tenant holds one install per name, and installing another publisher's is refused, naming the one it runs. Withdrawal is the platform's alone.

Status and history take `tenant_id` (the caller's tenant when omitted). Propagate, rollback and undeploy take `tenant_id` to act on one tenant's install; omitted, they act on every owner that has the bundle installed. Rollback and undeploy also take `publisher` to act on the owners that run that publisher's package.

### Registries

```python
from motet.core.bundles import bundle_registry as registry, registry_views as views

registry.get_install(redis, "acme", "sales").bundle_version     # the version acme runs
registry.installed_tenants(redis, "sales")                       # {"acme": "<version>", "globex": "<version>"}: tenants that exist now
registry.installed_publishers(redis, "sales")                    # {"acme": "acme", "globex": "platform"}
registry.publishers(redis)                                       # ["platform", "acme"]
views.entries(redis, "acme")                                     # acme's installs and the platform's shared ones
views.fleet_entry(redis, "sales")                                # the deployer's view, across registries
views.package_listing(redis, "acme")                             # what acme may install, from every publisher
```

A publisher's package versions (`get_package`, `list_versions`, `list_packages`) are read from the record while its tenant Valkey sleeps, so a publish's namespace checks, a listing or the gallery never wake it.

A withdrawn version is recorded in its publisher's registry (`withdrawn:{bundle}`), so `publish_package` and `install_package` refuse it; `mark_install_withdrawn` sets a running tenant's install status and history to `withdrawn`. The withdrawal wakes each tenant that holds an unused copy to remove its record and file; one that does not wake keeps both (`copies_kept`).

A package's bytes are in the artifact store (`MOTET_ARTIFACT_STORE_BACKEND`), under the owner's tenant. The rows are in Postgres (`bundle_record.py`, schema `catalog`), written by the platform worker and the API: each write is one transaction on one owner, and then `bundle_projection.py` projects the owner's registry into Valkey under `{owner}:bundle_registry:` at the record's revision. Every reader, a seat included, reads Valkey through the usual client (a seat through the gateway); a seat writes one row there, its own report. The platform worker's `imf.catalog.project` rebuilds an owner Valkey lost and advances its generation.

The deployer (the platform worker) writes packages, so it needs the same artifact store settings as the API and the workers. A leased seat has no store credentials: `fetch_package_bytes` asks the platform API with the seat's lease (`GET /api/v1/deploy/{bundle_id}/package`). A sync that loads several bundles from their packages fetches them in one batch first (`prefetch_seat_packages`, on the same pooled client); each is checked against its SHA-256, and a package the batch left out is fetched on its own by its load.

List and execute commands (including bundle-contributed ones) remain under **GET/POST /api/v1/commands**.

### Catalog descriptions and schemas

A package version's catalog carries more than name lists. Validate reads
the files without importing them (`@motet.command`, `@motet.tool` and
`@motet.on` by name, the YAML config); publish and hot deploy then run the
bundle's describe in its image, and its answer replaces the code's part of
the catalog. `GET /api/v1/commands` and the manage UI read these fields for
bundle rows:

| Field | Source |
|-------|--------|
| `commands`, `tools`, `handlers` | The bundle process's describe (validate's file read until publish) |
| `hosted_descriptors` | The describe: each command's and tool's `description` and Pydantic data class (`schema`) |

Core (non-bundle) commands take description/schema from the process
registry, not this catalog path.

### Adding bundle commands (recommended)

1. Use the **`@motet.command`** decorator in your bundle’s `commands/*.py`: `from motet_sdk import motet`, then `@motet.command(...)`. Bundle lint rejects any other command decorator name. A bundle's commands run in its bundle process, each call on a thread of the process's pool.
2. Define a Pydantic data class for input; use `motet` for tools, memory, etc.
3. Deploy the bundle via **POST /api/v1/deploy** (git or upload) or **`motet deploy git-deploy`** / **`motet deploy dir-deploy`**.
4. Commands are registered under **`bundle_id.command_type`** (e.g. `calculator.calculate`).
5. **Shared underscore modules**: files starting with `_` (e.g. `commands/_helpers.py`) are not loaded as module files, but the bundle process imports `bundle.<id>.commands` and `bundle.<id>.tools` as real packages (with `__path__`), so modules in each import shared code with a plain relative import: `from . import _helpers as h`.


See the developer guide **Your first bundle** for the full flow.

