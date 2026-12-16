# Bundle packages: reference

What a published bundle is as a package: who publishes it, who may install it, and what Manage's Packages tab shows for each. It does not cover the steps, which are in [Publish and install a bundle](./bundle-scoping-and-visibility.md), or the manifest, which is in [The bundle manifest, exec configuration and image](./bundle-manifest-and-image.md).

## Publishers

- Packages have a publisher: the platform, or a tenant whose admin published (a tenant's publish is private to it unless the deploy names who else may install it, `available_to`, with `*` for every tenant).
- A bundle with commands or tools is hosted, whoever publishes it: its code runs in its own bundle process.
- A tenant may publish any package type.
- An `app` or `skills` package has no code and loads on the tenant's standard workers; a tenant's is refused (publish, upload, hot deploy or install, with the reason) on a stack whose standard workers serve several tenants' bundles, and only the platform names an MCP server's image directly.
- A stack that does not host bundles (`MOTET_BUNDLE_HOSTING_ENABLED` off) refuses every bundle with code, the platform's too.
- The listing shows each package's publisher and, when the tenant already runs another publisher's package of the same name, `blocked_by`: a tenant holds one install per name, so the other has to be uninstalled first.

## Withdrawn versions

- A platform admin may withdraw a package version (`POST /api/v1/deploy/my-bundle/withdraw`): it leaves the listing, and a tenant that runs it keeps running with its install marked `withdrawn` until it changes the version.
- An install whose version its publisher withdrew is marked **withdrawn** with the reason; its workers keep running it until the tenant changes version or rolls back.
- A platform admin also sees the versions each publisher withdrew and can withdraw one (**Withdraw** on the version, reason required).

## Manage's Packages tab

**Tools › Bundles › Packages** shows the organization in the header scope. A tenant's admin acts on its own tenant; a platform admin on the tenant in scope.

- Each package the tenant may install, one row per publisher and name, its versions (manifest and content version, when and by whom each was published, hosted or not), the version the tenant runs with `pinned` or `follows latest` and the last deploy's status, and the actions **Install** (the newest or a chosen version; a platform admin may pick several tenants), **Change version**, **Roll back** (a version the tenant ran before, from its history) and **Uninstall**.
- The install and change-version confirmation is where a tenant admin consents to the package's reach: it lists, in plain terms, what the version's code may use beyond its own commands and tools (its manifest's `permissions`: tools, core commands, agents, workflows and credentials it names, and its level of memory, artifacts, conversations, models, events and schedules access) and the bundles it `depends_on`; a `*` entry is flagged, and a change of version shows what it newly asks for or drops compared with the version the tenant runs.
- When the version depends on bundles the tenant does not run, the confirmation lists them under **Also installs**, each with what it reaches, and installs them first.
- **Uninstall** names the installed bundles that depend on the one being removed and removes them with it.
- A row whose bundle depends on one the tenant does not run (a publish installs without checking) is marked **needs** with the names, and each version says what it was published with: the version of each bundle it depends on that its publisher held then.
- Each action confirms, then shows the deploy result: status, the workers that acked, failed or are still pending, and the deployer's note.
- **Details** opens the install, what it reaches, the live workers' reports for it, and its history.
- A tenant holds one install per name: a row whose name the tenant runs from another publisher says so and offers to uninstall that one first.
- Uninstalling the last tenant that runs a publisher's package removes that publisher's versions of it, so it has to be published again before anyone can install it.

## Skills packages made in Manage

- **Add skills** on the Skills page (`/manage/<organization>/tools/skills`) makes a skills package from Agent Skills folders in a git repository or a zip archive: name the source and what the scripts may reach, preview what would be published (the skills, any folders skipped and why, licenses, the scripts' packages, the programs each skill needs, lint findings), then publish exactly that for the organization in the header.
- Each skill's **Package** links to its package on the Packages tab, where the version row shows where an imported package came from.
