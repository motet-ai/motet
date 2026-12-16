# Configuration snippets

Committed **YAML and static config** fragments used as references or deployed alongside Motet.

## Files here

Typically include the operator's MCP server catalog (`operator_mcp_servers.yaml`) and **`model_profiles.yaml`** (the platform tenant's model profiles, seeded on every stack) with **`model_profiles.local.yaml`** (the local stack's `acme` profiles) — exact filenames may evolve; inspect this directory before wiring automation.

**`lockbox_templates.yaml`** names the services a person can make a lockbox entry for (`github`, a token; `google_workspace`, a sign-in): the title, the kinds of entry accepted, the help text, the one request that checks a token and names its account, the response header that reports its expiry, how a person signs in, and the `proxy` block that says where the service's entries may be used from a workspace. `motet/core/security/lockbox_templates.py` loads it; `MOTET_LOCKBOX_TEMPLATES` names another file.

Operational secrets belong in Vault or deployment-specific secret stores — **do not** commit real credentials here.
