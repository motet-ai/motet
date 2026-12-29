# Publish and install a bundle

For a developer who publishes bundles, and an admin who installs them. You will publish a bundle, install it for an organization, and check that what it holds can be seen and run. It is done with `motet deploy`, the deploy API, or in Manage under **Tools › Bundles**.

## Before you publish

- Use a stable `namespace` and `name` in `manifest.yaml`
- Write bare names in the bundle and call them by the qualified name (`<namespace>.<name>`)
- Keep names stable across versions where possible
- Validate with lint before deploy

Everything a bundle holds is named `<namespace>.<name>`, with the `namespace` from `manifest.yaml`. You write the bare name (`hello`, `lookup_customer`); Motet adds the prefix when the bundle loads, and callers use the qualified name. Two bundles of one product (`sales`, an `app` bundle, and `sales-tools`, a `tools` bundle) share a namespace.

Examples, for the namespace `my-bundle`:

- command type: `my-bundle.hello`
- tool name: `my-bundle.lookup_customer`
- workflow id: `my-bundle.enrich_account`
- agent id: `my-bundle.research_agent`

## Publish

Deploy from the current directory (zip and upload) or from git:

```bash
# Zip and upload (works from any machine)
motet deploy dir-deploy .

# As a platform admin, say who it is for: one organization (repeatable), or '*' for every one
motet deploy dir-deploy . --tenant-id acme

# Or from git (server clones the repo)
motet deploy git-deploy --repo-url https://github.com/org/repo --branch main --path bundles/my-bundle
```

Or call the API directly:

```bash
curl -X POST $MOTET_API_URL/api/v1/deploy \
  -H "Authorization: Bearer $MOTET_JWT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"repo_url": "https://github.com/org/repo", "branch": "main", "path": "bundles/my-bundle"}'
```

A tenant's admin deploys from a public `https` repository. For a private one, store a token in your organization's vault (shared with the organization, or your own) and name it with `repo_creds_path` in the API call; it is sent only to the repository's host.

The API returns `202 Accepted` with a `deploy_job_id`, a `status_url` and `installed_for`, the organizations the bundle is for (`["*"]` for every one). Poll the status URL to see per-worker ack and any errors.

A tenant's admin or service account may publish any type: a `tools` bundle's code runs in its own bundle process on the tenant's bundle seat (Docker seats on the local stack), and a `skills` or `app` bundle loads in the organization's own workers. `motet deploy namespaces` lists your organization's namespaces and their bundles.

In Manage (Tools › Bundles, `/manage/<organization>/tools/bundles`), **Deploy (git)** and **Upload** publish the same way, for the organization in the header scope (their button names it, or says every organization), and the **Packages** tab installs a published version for a tenant, changes or rolls back the version it runs, or uninstalls it.

## Install it for an organization

A bundle is installed per tenant. Each tenant has its own bundle registry, which names the bundles it has installed and the version of each it runs.

| Deploy targeting | What is installed |
|---|---|
| `tenant_ids: ["acme"]` | The bundle for `acme`, at the version deployed |
| `tenant_ids: ["acme", "globex"]` | The bundle for both. A later deploy that names only `globex` changes `globex`'s version and leaves `acme`'s |
| `tenant_ids: ["*"]` (a platform admin) | A shared bundle: every tenant gets it and follows the newest version deployed this way |
| No `tenant_ids` | An organization's admin or service account: the bundle for their own tenant. A platform admin: refused (422), so a bundle never reaches every organization by omission |

- A tenant that has not installed a bundle sees none of its commands, tools, agents or workflows.
- Two tenants can run different versions of one bundle.
- A tenant that uninstalls a shared bundle is not given it again by a later deploy; installing it for that tenant by name brings it back.

Who may deploy: an admin, or a service account. A platform admin (`motet-admin` in the `operator` organization) publishes for the tenants it names, or for every one with `*`, and otherwise acts for the tenant named, or for every owner when none is; an admin of a product tenant acts for its own tenant only, and its publishes are targeted at it.

```bash
# What acme has installed (its own installs and the shared ones)
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -s "$MOTET_API_URL/api/v1/deploy?tenant_id=acme" | jq '.bundles[] | {bundle_id, manifest_version, bundle_version, shared}'

# The package versions acme may install, and the one it runs
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -s "$MOTET_API_URL/api/v1/deploy/packages?tenant_id=acme" | jq .

# Install the newest published version of a bundle for acme (or a version with {"bundle_version": "..."})
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -X POST "$MOTET_API_URL/api/v1/deploy/my-bundle/install?tenant_id=acme" -H "Content-Type: application/json" -d '{}'

# Uninstall a bundle for acme only
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -X DELETE "$MOTET_API_URL/api/v1/deploy/my-bundle?tenant_id=acme"
```

From a terminal the same are `motet deploy list --tenant-id acme`, `motet deploy packages`, `motet deploy install my-bundle` and `motet deploy undeploy my-bundle`, and `motet deploy rollback my-bundle --version <bundle_version>` puts back a version the organization ran before. In Manage they are on the **Packages** tab, where **Install** shows what the package's code may reach before you accept it ([Bundle packages: reference](./bundle-packages-reference.md#manages-packages-tab)).

## Check that it can be seen and run

What a caller sees depends on who is asking: their organization, project, identity and roles. Seeing and running are two things:

- **Visible** means the caller can see the item in discovery/list APIs
- **Executable** means there is a suitable worker/path that can run it in the same context

A platform admin lists every organization's bundles with `GET /api/v1/deploy?tenant_id=__all__` (`motet deploy list --tenant-id __all__`): one entry per organization and bundle, with `tenant_id` naming whose it is (`platform` for the platform's own and the ones shared with every organization). An organization that is asleep is listed too, and is not woken. In Manage, **Bundles** with **All organizations** selected shows the same list with an Organization column, and **Undeploy** removes the bundle from that row's organization only; on a row marked **Every organization** it removes it from all of them.

After deploy, list APIs accept optional `tenant_id` / `project_id` (the Manage header selectors). Omitted means All organizations / All projects for a global-scope caller.

1. List commands:
```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -s $MOTET_API_URL/api/v1/commands | jq .
```

2. List tools:
```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -s $MOTET_API_URL/api/v1/tools | jq .
```

3. List workflows:
```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -s $MOTET_API_URL/api/v1/workflows | jq .
```

4. List agents:
```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -s $MOTET_API_URL/api/v1/agents | jq .
```

5. Execute one namespaced artifact:
```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -X POST $MOTET_API_URL/api/v1/commands/my-bundle.hello/execute \
  -H "Content-Type: application/json" \
  -d '{"data": {"message": "scope smoke test"}}'
```

## When it is listed but does not run

- **Artifact not listed**: wrong namespace, scope mismatch, or deploy did not load on expected workers
- **Artifact listed but not executable**: no worker serving its component, or stale worker load state
- **Agent listed but behaves unexpectedly**: referenced tools/workflows exist but are not visible in the caller scope

If you see "discovered but failed at execution", check:

- whether a worker (for a hosted bundle, its bundle seat) serves the command's component
- targeting/routing config
- stale worker state after deploy/reload

## The limits

- Publish refuses a namespace another publisher holds (the first publish of a namespace claims it), a name another of your bundles in the namespace already declares, and, on a stack whose standard workers serve several organizations, an organization's `skills` or `app` bundle.
- A stack that does not host bundles (`MOTET_BUNDLE_HOSTING_ENABLED` off) refuses every bundle with code, the platform's too.
- An organization holds one install per name. A package of the same name from another publisher has to be uninstalled first.
- Uninstalling the last tenant that runs a publisher's package removes that publisher's versions of it, so it has to be published again before anyone can install it.
- A publish installs without checking that the bundles it depends on are installed.

## Where to go next

- [Bundle packages: reference](./bundle-packages-reference.md): publishers, withdrawn versions, and everything Manage's Packages tab shows
- [Your first bundle](./your-first-bundle.md): publish one, start to finish
- [The bundle manifest and image](./bundle-manifest-and-image.md): types, namespaces and what a manifest may ask for
- [Integrations and packages](./integrations-and-packages.md): the same installs, as an organization's admin sees them
- [Worker Targeting Guide](./worker-targeting-guide.md): where a bundle's commands run
