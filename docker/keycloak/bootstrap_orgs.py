"""
Motet - Keycloak Organization Bootstrap

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Utility script that shells into the Keycloak container via docker-compose
    and uses `kcadm.sh` to ensure canonical organizations exist inside the
    imported `motet` realm. Intended to seed catalog tenants (`acme`,
    `operator`, `platform`) without manually clicking through the admin
    console. The realm imports no users. On the local and test stacks the
    script adds the sample accounts the realm lacks (`SAMPLE_ACCOUNTS`,
    through Keycloak's partial import, as the realm import would):
    `motet-admin` (root@motet.localhost) in `operator`, the organization
    staff sign in to, and `acme-user` and `acme-admin` in `acme`. `platform` holds the platform's own state and has no
    members: each run removes any member it finds there.

    A hosted stack (`--hosted`) gets no sample account and no sample
    organization: `operator` and `platform` only. Its first platform
    admin (`--first-admin-email`, default `MOTET_FIRST_ADMIN_EMAIL`) is
    made with the realm role `motet-admin`, in `operator`, and no password;
    each run that finds it still without one has Keycloak mail it a link
    to set its own (valid 24 hours), so no password exists outside
    Keycloak. `--hosted` needs that address and the realm's mail server.
    It also secures the realms for strangers (`HOSTED_REALM_SECURITY`:
    HTTPS outside private addresses, brute-force lockout, a password
    policy; the master realm's HTTPS rule). The local stack's realms keep
    Keycloak's development settings.

    The `organization` claim is the bare list of the person's organization
    aliases (no ids or attributes), so tokens stay small; Motet names
    organizations from its tenant catalog.

    Roles are per organization: a person holds role `R` in organization `O`
    through `O`'s own group `roles/R` (an organization group, which only
    its members can join). The organization-group mapper on the
    `organization` scope names those groups in the token, under the
    organization: `{"O": {"groups": ["/roles/R"]}}`. `admin@acme.localhost`
    is acme's `tenant-admin` that way. A realm group `/orgs/O/roles/R` is
    moved into `O`'s own group and deleted on each run. The realm role
    `motet-admin` is the only realm role Motet reads; the realm role
    `tenant-admin` is retired: each holder who belongs to exactly one
    organization is put in that organization's `tenant-admin` group, a
    holder of several is reported and left for an operator to place, and
    the realm role is deleted.

    Given a secret (`--people-client-secret`, default
    `MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET`), the script also ensures the
    service account Motet's API changes people with (`motet-people`): the
    `kc-admin-api` scope, the role `manage-organizations`, and one
    fine-grained permission on Users (`view`, `manage-group-membership`).
    It cannot create, edit or delete a user or reset a password.

    The realm's token times (``REALM_TOKEN_TIMES``: a 5-minute access
    token, a sign-in that ends after 30 minutes without a refresh or 10
    hours in all, Keycloak's refresh-token rotation off since Motet
    rotates its own refresh handle) are set on a realm that already
    exists; the realm import carries the same values for a new one.
    The ``motet-ai-stack`` client's device authorization (``motet auth
    login --device``) is switched on the same way (``ensure_device_grant``).

    Invitations need two realm settings, which the script applies when
    given them: mail (`--smtp-host` and its companions, default
    `MOTET_SMTP_*`), which Keycloak sends invitation links with,
    and the application's URL (`--app-url`, default
    `MOTET_KEYCLOAK_APP_URL`), where a person lands after accepting one.

    Given a second secret (`--platform-client-secret`, default
    `MOTET_KEYCLOAK_PLATFORM_CLIENT_SECRET`), it ensures the platform
    workers' service account (`motet-platform`), which their people sweep
    signs in with: the realm-management roles `manage-organizations` and
    `manage-users`. The sweep, not this script, does the
    recurring work (making invited members unmanaged, and dropping removed
    memberships where a stack asks for that): this script runs only when a
    stack starts or is deployed.

Dependencies:
    - Python 3.14 (the keycloak-bootstrap image's; standard library only)
    - docker-compose CLI available on PATH
    - Running `keycloak` service defined in docker-compose.distributed.yml

Usage:
    python docker/keycloak/bootstrap_orgs.py \
        --compose-file docker-compose.distributed.yml \
        --realm motet

    # Add additional organizations
    python docker/keycloak/bootstrap_orgs.py \
        --org demo-org:"Demo Org":"Sample tenant" \
        --org acme:"Acme":"Sample product tenant" \
        --org operator:"Motet Operator":"The organization staff sign in to"

Notes:
    - The script is idempotent: existing organizations are detected via the
      Keycloak Admin REST API before any create calls.
    - An organization planned as exclusive keeps only its planned members:
      anyone else is removed from it and from its `/orgs/<slug>` group.
    - Credentials default to KEYCLOAK_ADMIN / KEYCLOAK_ADMIN_PASSWORD env vars.
    - All commands are executed inside the running Keycloak container using
      `docker-compose exec -T keycloak /opt/keycloak/bin/kcadm.sh`.
    - Organization groups need Keycloak 26.6 or newer.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

COMPOSE_BINARY_DEFAULT = os.getenv("DOCKER_COMPOSE_BIN", "docker compose")
DIRECT_KCADM_PATH_DEFAULT = os.getenv(
    "KC_BOOTSTRAP_KCADM", "/opt/keycloak/bin/kcadm.sh"
)

USE_DIRECT_KCADM = False
DIRECT_KCADM_PATH = DIRECT_KCADM_PATH_DEFAULT
COMPOSE_COMMAND: List[str] = shlex.split(COMPOSE_BINARY_DEFAULT)

GROUPS_CLAIM = "groups"
TENANT_ADMIN_ROLE = "tenant-admin"
# The realm role of platform staff (in the operator organization).
PLATFORM_ADMIN_ROLE = "motet-admin"
# How long the first platform admin's set-password link lasts.
FIRST_ADMIN_LINK_SECONDS = 24 * 3600
# An organization's own group that holds its role groups.
ROLE_GROUPS_PARENT = "roles"


@dataclass(frozen=True)
class OrganizationPlan:
    name: str
    display_name: str
    description: Optional[str] = None
    member_emails: List[str] = field(default_factory=list)
    # Only the planned members belong: anyone else is removed on each run.
    exclusive: bool = False
    # role -> emails holding it in this organization (its own group `roles/<role>`)
    role_members: Dict[str, List[str]] = field(default_factory=dict)


def _sample_account(username: str, email: str, first: str, last: str, password: str, group: str,
                    realm_roles: Optional[List[str]] = None) -> Dict[str, Any]:
    account: Dict[str, Any] = {
        "username": username, "email": email, "emailVerified": True, "enabled": True,
        "firstName": first, "lastName": last,
        "credentials": [{"type": "password", "value": password, "temporary": False}],
        "groups": [group],
    }
    if realm_roles:
        account["realmRoles"] = realm_roles
    return account


# The local and test stacks' sample accounts (the local docs print their
# passwords). A hosted stack never gets them: --hosted makes its first
# platform admin instead.
SAMPLE_ACCOUNTS: List[Dict[str, Any]] = [
    _sample_account("motet-admin", "root@motet.localhost", "Motet", "Admin", "RootPassword1!", "/orgs/operator",
                    [PLATFORM_ADMIN_ROLE]),
    _sample_account("acme-user", "demo@acme.localhost", "Acme", "User", "AcmeUser1!", "/orgs/acme/prod"),
    _sample_account("acme-admin", "admin@acme.localhost", "Acme", "Admin", "AcmeAdmin1!", "/orgs/acme/prod"),
]


def run_command(cmd: List[str], *, capture_output: bool = False) -> str:
    """Run a shell command and return stdout when requested."""
    max_attempts = 8
    retry_delay_seconds = 2.0

    for attempt in range(1, max_attempts + 1):
        try:
            result = subprocess.run(
                cmd,
                check=True,
                capture_output=True,
                text=True,
            )
            stdout = result.stdout.strip() if result.stdout else ""
            stderr = result.stderr.strip() if result.stderr else ""

            # Preserve some visibility when callers don't request captured output.
            if not capture_output:
                if stdout:
                    print(stdout)
                if stderr:
                    print(stderr)
                return ""

            return stdout
        except subprocess.CalledProcessError as exc:
            stdout = exc.stdout.strip() if exc.stdout else ""
            stderr = exc.stderr.strip() if exc.stderr else ""
            combined_output = "\n".join([part for part in (stdout, stderr) if part])

            # kcadm sometimes fails with "Cannot parse the JSON [unknown_error]" when Keycloak returns
            # a non-JSON error payload (typically during brief internal transitions). This is usually
            # transient; retrying makes the bootstrap job robust across cold starts.
            retryable_parse_error = "Cannot parse the JSON" in combined_output
            is_last_attempt = attempt >= max_attempts
            if retryable_parse_error and not is_last_attempt:
                print(
                    f"⚠️  kcadm returned non-JSON error payload; retrying ({attempt}/{max_attempts})..."
                )
                time.sleep(retry_delay_seconds)
                continue

            raise RuntimeError(
                f"Command failed: {' '.join(cmd)}\n{combined_output}"
            ) from exc


def _is_transient_kcadm_error(error: RuntimeError) -> bool:
    """Return True when a kcadm error looks like a transient Keycloak startup issue."""
    message = str(error)
    retry_markers = (
        "Cannot parse the JSON",
        "unknown_error",
        "Connection refused",
        "Connection reset",
        "Connection aborted",
        "EOF",
        "502 Bad Gateway",
        "503 Service Unavailable",
        "504 Gateway Timeout",
    )
    return any(marker in message for marker in retry_markers)


def wait_for_kcadm_json(
    compose_file: str,
    args: List[str],
    *,
    description: str,
    max_attempts: int = 15,
    retry_delay_seconds: float = 2.0,
) -> Any:
    """Poll a kcadm JSON command until it returns a parseable response."""
    for attempt in range(1, max_attempts + 1):
        try:
            payload = run_kcadm_json(compose_file, args)
        except RuntimeError as exc:
            if _is_transient_kcadm_error(exc) and attempt < max_attempts:
                print(
                    f"⏳ {description} not ready; retrying ({attempt}/{max_attempts})..."
                )
                time.sleep(retry_delay_seconds)
                continue
            raise

        if payload is not None:
            return payload

        if attempt < max_attempts:
            print(
                f"⏳ {description} not ready; retrying ({attempt}/{max_attempts})..."
            )
            time.sleep(retry_delay_seconds)

    raise RuntimeError(f"{description} did not become ready after {max_attempts} attempts")


def wait_for_realm_ready(compose_file: str, realm: str) -> Dict[str, Any]:
    """Wait until the target realm is visible via the admin API."""
    realm_cfg = wait_for_kcadm_json(
        compose_file,
        ["get", f"realms/{realm}"],
        description=f"Realm '{realm}'",
    )
    if not isinstance(realm_cfg, dict) or realm_cfg.get("realm") != realm:
        raise RuntimeError(f"Realm '{realm}' returned unexpected payload: {realm_cfg}")
    return realm_cfg


def build_kcadm_command(compose_file: str, kcadm_args: List[str]) -> List[str]:
    """Return the command used to invoke kcadm either directly or via compose."""
    if USE_DIRECT_KCADM:
        return [DIRECT_KCADM_PATH, *kcadm_args]

    return [
        *COMPOSE_COMMAND,
        "-f",
        compose_file,
        "exec",
        "-T",
        "keycloak",
        "/opt/keycloak/bin/kcadm.sh",
        *kcadm_args,
    ]


def login(
    compose_file: str,
    server: str,
    admin_realm: str,
    username: str,
    password: str,
) -> None:
    """Authenticate kcadm inside the container."""
    cmd = build_kcadm_command(
        compose_file,
        [
            "config",
            "credentials",
            "--server",
            server,
            "--realm",
            admin_realm,
            "--user",
            username,
            "--password",
            password,
        ],
    )
    run_command(cmd)


def ensure_organizations_enabled(compose_file: str, realm: str) -> None:
    """Enable Organizations for a realm when the realm-level toggle is off.

    Even if the Keycloak server is started with `--features=organization`, the realm may still have
    `organizationsEnabled=false`, which makes the Organizations Admin API unavailable.
    """
    realm_cfg = run_kcadm_json(compose_file, ["get", f"realms/{realm}"]) or {}
    if realm_cfg.get("organizationsEnabled") is True:
        return

    print(f"🔧 Enabling Organizations feature for realm '{realm}'")
    cmd = build_kcadm_command(
        compose_file,
        [
            "update",
            f"realms/{realm}",
            "-s",
            "organizationsEnabled=true",
        ],
    )
    run_command(cmd)


LOGIN_THEME = "motet"


def ensure_login_theme(compose_file: str, realm: str) -> None:
    """Point the realm's sign-in pages at the Motet theme the Keycloak image carries.

    A realm import sets this only when the realm is first created, so a realm
    that already exists gets it here.
    """
    realm_cfg = run_kcadm_json(compose_file, ["get", f"realms/{realm}"]) or {}
    if realm_cfg.get("loginTheme") == LOGIN_THEME:
        return

    print(f"🔧 Setting login theme '{LOGIN_THEME}' for realm '{realm}'")
    run_command(build_kcadm_command(
        compose_file, ["update", f"realms/{realm}", "-s", f"loginTheme={LOGIN_THEME}"],
    ))


# The realm's sign-in times, stated rather than left to Keycloak's defaults:
# a 5-minute access token, a sign-in that ends after 30 minutes without a
# refresh or 10 hours in all. Motet rotates its own refresh handle, so
# Keycloak's refresh-token rotation stays off. realm-motet.json carries the
# same values for a new realm.
REALM_TOKEN_TIMES = {
    "accessTokenLifespan": 300,
    "ssoSessionIdleTimeout": 1800,
    "ssoSessionMaxLifespan": 36000,
    "revokeRefreshToken": False,
}


# A hosted stack's sign-in realm faces strangers: HTTPS required except from
# private addresses (Keycloak's "external"; nginx terminates TLS and the stack's
# services call in over HTTP), failed sign-ins lock the account for 1 minute
# after 10 failures, rising to 15 minutes, never permanently, and passwords of
# 12 characters at least that are not the email or username. A password set
# before the policy keeps working until it is changed.
HOSTED_REALM_SECURITY: Dict[str, Any] = {
    "sslRequired": "external",
    "bruteForceProtected": True,
    "permanentLockout": False,
    "failureFactor": 10,
    "waitIncrementSeconds": 60,
    "maxFailureWaitSeconds": 900,
    "maxDeltaTimeSeconds": 43200,
    "passwordPolicy": "length(12) and notEmail and notUsername",
}
# The master realm (Keycloak's own admin, behind nginx's admin allowlist): HTTPS outside private addresses.
HOSTED_ADMIN_REALM_SECURITY: Dict[str, Any] = {"sslRequired": "external"}


def ensure_realm_settings(compose_file: str, realm: str, settings: Dict[str, Any]) -> None:
    """Set each of ``settings`` the realm does not already have."""
    realm_cfg = run_kcadm_json(compose_file, ["get", f"realms/{realm}"]) or {}
    wrong = {key: value for key, value in settings.items() if realm_cfg.get(key) != value}
    if not wrong:
        return
    print(f"🔧 Setting {', '.join(sorted(wrong))} on realm '{realm}'")
    args = ["update", f"realms/{realm}"]
    for key, value in wrong.items():
        args += ["-s", f"{key}={json.dumps(value)}"]
    run_command(build_kcadm_command(compose_file, args))


def ensure_token_times(compose_file: str, realm: str) -> None:
    """Set the realm's token times (``REALM_TOKEN_TIMES``) on a realm that already exists.

    A realm import sets them only when the realm is first created.
    """
    ensure_realm_settings(compose_file, realm, REALM_TOKEN_TIMES)


DEVICE_GRANT_ATTRIBUTE = "oauth2.device.authorization.grant.enabled"


def ensure_device_grant(compose_file: str, realm: str, client_id: str) -> None:
    """Allow the client's device authorization (``motet auth login --device``) on a realm that already exists."""
    clients = run_kcadm_json(compose_file, ["get", "clients", "-r", realm, "-q", f"clientId={client_id}"])
    client = clients[0] if isinstance(clients, list) and clients else None
    if not client:
        raise RuntimeError(f"client '{client_id}' not found in realm '{realm}'")
    if (client.get("attributes") or {}).get(DEVICE_GRANT_ATTRIBUTE) == "true":
        return
    print(f"🔧 Allowing device sign-in for client '{client_id}' in realm '{realm}'")
    run_command(build_kcadm_command(compose_file, [
        "update", f"clients/{client['id']}", "-r", realm, "-s", f'attributes."{DEVICE_GRANT_ATTRIBUTE}"=true',
    ]))


def run_kcadm_json(compose_file: str, args: List[str]) -> Any:
    """Execute kcadm with JSON output."""
    cmd = build_kcadm_command(compose_file, args)
    output = run_command(cmd, capture_output=True)
    if not output:
        return None
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return None


def fetch_existing_orgs(compose_file: str, realm: str, search: str) -> List[dict]:
    """Return Keycloak organizations matching the search string."""
    cmd = build_kcadm_command(
        compose_file,
        [
            "get",
            "organizations",
            "-r",
            realm,
            "-q",
            f"search={search}",
        ],
    )
    output = run_command(cmd, capture_output=True)
    try:
        data = json.loads(output or "[]")
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def ensure_organization(compose_file: str, realm: str, plan: OrganizationPlan) -> None:
    """Create the organization when it does not exist yet."""
    try:
        existing = fetch_existing_orgs(compose_file, realm, plan.name)
        org_api_available = True
    except RuntimeError as exc:
        if _organizations_api_missing(exc):
            _ensure_group_fallback(compose_file, realm, plan)
            return
        raise

    if not org_api_available:
        return

    org = _select_org(existing, plan.name)
    org_id: Optional[str] = None
    if org:
        org_id = org.get("id")
        print(f"✔ Organization '{plan.name}' already present (id={org_id})")
    else:
        org_id = _create_organization_via_api(compose_file, realm, plan)

    if org_id:
        _ensure_org_attributes(compose_file, realm, org_id, plan)

    ensure_group_path(compose_file, realm, "/orgs")
    tenant_group_id = ensure_group_path(compose_file, realm, f"/orgs/{plan.name}")
    print(f"✔ Ensured group-backed tenant '/orgs/{plan.name}'")

    if plan.member_emails:
        _ensure_plan_members(
            compose_file=compose_file,
            realm=realm,
            org_id=org_id,
            tenant_group_id=tenant_group_id,
            tenant_group_path=f"/orgs/{plan.name}",
            member_emails=plan.member_emails,
        )
    _ensure_plan_roles(compose_file, realm, plan, org_id)
    if plan.exclusive:
        _remove_unplanned_members(
            compose_file=compose_file,
            realm=realm,
            org_id=org_id,
            tenant_group_id=tenant_group_id,
            plan=plan,
        )


def role_group_label(org: str, role: str) -> str:
    """How messages name the group that gives `role` in organization `org`."""
    return f"{org}: {ROLE_GROUPS_PARENT}/{role}"


def _organization_groups(compose_file: str, realm: str, org_id: str, parent_id: Optional[str] = None) -> List[dict]:
    """An organization's own groups at one level: top level, or the children of `parent_id`."""
    path = f"organizations/{org_id}/groups"
    if parent_id:
        path = f"{path}/{parent_id}/children"
    data = run_kcadm_json(compose_file, ["get", path, "-r", realm, "-q", "max=1000"])
    return [g for g in data if isinstance(g, dict)] if isinstance(data, list) else []


def _ensure_organization_group(
    compose_file: str, realm: str, org_id: str, parent_id: Optional[str], name: str,
) -> str:
    """The id of the organization's group `name` under `parent_id` (top level when None), created when missing."""
    def find() -> Optional[str]:
        return next(
            (g.get("id") for g in _organization_groups(compose_file, realm, org_id, parent_id) if g.get("name") == name),
            None,
        )

    group_id = find()
    if group_id:
        return group_id
    path = f"organizations/{org_id}/groups"
    if parent_id:
        path = f"{path}/{parent_id}/children"
    run_command(build_kcadm_command(compose_file, ["create", path, "-r", realm, "-s", f"name={name}"]))
    group_id = find()
    if not group_id:
        raise RuntimeError(f"Organization group '{name}' was not created in organization {org_id}")
    return group_id


def ensure_role_group(compose_file: str, realm: str, org_id: str, role: str) -> str:
    """The id of the organization's group `roles/<role>`, created when missing."""
    parent_id = _ensure_organization_group(compose_file, realm, org_id, None, ROLE_GROUPS_PARENT)
    return _ensure_organization_group(compose_file, realm, org_id, parent_id, role)


def ensure_user_has_role(
    compose_file: str, realm: str, org_id: str, org_name: str, role: str, user_id: str,
) -> None:
    """Put a member of the organization in its group `roles/<role>`. Keycloak refuses a non-member."""
    group_id = ensure_role_group(compose_file, realm, org_id, role)
    members = run_kcadm_json(
        compose_file,
        ["get", f"organizations/{org_id}/groups/{group_id}/members", "-r", realm, "--fields", "id", "-q", "max=10000"],
    )
    if isinstance(members, list) and any(isinstance(m, dict) and m.get("id") == user_id for m in members):
        return
    # Joining is a PUT to .../groups/{groupId}/members/{userId} with an empty body.
    run_command(build_kcadm_command(
        compose_file,
        ["update", f"organizations/{org_id}/groups/{group_id}/members/{user_id}", "-r", realm, "-b", "{}"],
    ))
    print(f"✔ Added user {user_id} to role group '{role_group_label(org_name, role)}'")


def _organization_id(compose_file: str, realm: str, name: str) -> Optional[str]:
    """The id of the organization with alias `name`, or None."""
    org = _select_org(fetch_existing_orgs(compose_file, realm, name), name)
    return org.get("id") if org else None


def _ensure_plan_roles(compose_file: str, realm: str, plan: OrganizationPlan, org_id: Optional[str]) -> None:
    """Put each planned role holder in the organization's role group."""
    if not plan.role_members:
        return
    if not org_id:
        print(
            f"⚠️  '{plan.name}' has planned roles and no Keycloak organization; roles live in an "
            f"organization's own groups, so none was given",
            file=sys.stderr,
        )
        return
    for role, emails in plan.role_members.items():
        for email in emails:
            user = _find_user_by_email(compose_file, realm, email)
            if not user or not user.get("id"):
                print(
                    f"⚠️  User with email '{email}' not found in realm '{realm}'; "
                    f"skipping role '{role_group_label(plan.name, role)}'",
                    file=sys.stderr,
                )
                continue
            ensure_user_has_role(compose_file, realm, org_id, plan.name, role, user["id"])


def move_realm_role_groups(compose_file: str, realm: str) -> None:
    """Move every realm role group `/orgs/<org>/roles/<role>` into the organization's own group, then delete it.

    Motet reads roles from an organization's own groups only. A member of a
    realm role group who is not a member of the organization is reported and
    gets nothing: Keycloak keeps an organization's groups to its members.
    """
    orgs_root = _find_child_group(compose_file, realm, None, "orgs")
    if not orgs_root:
        return
    for tenant_group in _list_child_groups(compose_file, realm, orgs_root.get("id")):
        slug = str(tenant_group.get("name") or "")
        roles_parent = _find_child_group(compose_file, realm, tenant_group.get("id"), ROLE_GROUPS_PARENT)
        if not roles_parent:
            continue
        org_id = _organization_id(compose_file, realm, slug)
        for role_group in _list_child_groups(compose_file, realm, roles_parent.get("id")):
            role = str(role_group.get("name") or "")
            members = run_kcadm_json(
                compose_file,
                ["get", f"groups/{role_group.get('id')}/members", "-r", realm, "--fields", "id,email", "-q", "max=10000"],
            )
            for member in members if isinstance(members, list) else []:
                who = member.get("email") or member.get("id")
                if not org_id:
                    print(f"⚠️  '{who}' held '{role}' in '/orgs/{slug}', which has no organization; not moved",
                          file=sys.stderr)
                    continue
                try:
                    ensure_user_has_role(compose_file, realm, org_id, slug, role, member["id"])
                except RuntimeError as exc:
                    print(f"⚠️  '{who}' held '{role}' in '{slug}' and was not moved ({exc}); "
                          f"add them to the organization, then to {role_group_label(slug, role)}", file=sys.stderr)
        run_command(build_kcadm_command(compose_file, ["delete", f"groups/{roles_parent.get('id')}", "-r", realm]))
        print(f"✔ Moved the realm role groups of '/orgs/{slug}' into the organization's own groups")


def _tenant_group_slugs(groups: Any) -> List[str]:
    """Organizations a user's groups make them a member of (`/orgs/<slug>`)."""
    slugs: List[str] = []
    for group in groups if isinstance(groups, list) else []:
        parts = [p for p in str((group or {}).get("path") or "").split("/") if p]
        if len(parts) == 2 and parts[0] == "orgs":
            slugs.append(parts[1])
    return list(dict.fromkeys(slugs))


def retire_realm_tenant_admin(compose_file: str, realm: str) -> None:
    """Move holders of the realm role `tenant-admin` into their organization's group, then delete the role.

    A holder of one organization joins its `roles/tenant-admin` group; a
    holder in several, or none, is reported and gets nothing: which one they
    administer is not knowable from the realm role.
    """
    try:
        holders = run_kcadm_json(
            compose_file, ["get", f"roles/{TENANT_ADMIN_ROLE}/users", "-r", realm, "--fields", "id,username"],
        )
    except RuntimeError as exc:
        if "not found" in str(exc).lower() or "404" in str(exc):
            return
        raise
    for holder in holders if isinstance(holders, list) else []:
        user_id, username = holder.get("id"), holder.get("username")
        groups = run_kcadm_json(compose_file, ["get", f"users/{user_id}/groups", "-r", realm, "--fields", "id,path"])
        slugs = _tenant_group_slugs(groups)
        if len(slugs) != 1:
            print(
                f"⚠️  '{username}' held the realm role '{TENANT_ADMIN_ROLE}' and belongs to "
                f"{len(slugs)} organizations ({', '.join(slugs) or 'none'}); add them to "
                f"{role_group_label('<org>', TENANT_ADMIN_ROLE)} for the organization they administer",
                file=sys.stderr,
            )
            continue
        org_id = _organization_id(compose_file, realm, slugs[0])
        if not org_id:
            print(f"⚠️  '{username}' held the realm role '{TENANT_ADMIN_ROLE}' and '{slugs[0]}' has no organization",
                  file=sys.stderr)
            continue
        ensure_user_has_role(compose_file, realm, org_id, slugs[0], TENANT_ADMIN_ROLE, user_id)
    run_command(build_kcadm_command(compose_file, ["delete", f"roles/{TENANT_ADMIN_ROLE}", "-r", realm]))
    print(f"✔ Retired the realm role '{TENANT_ADMIN_ROLE}'; it is per organization now")


def _remove_unplanned_members(
    *,
    compose_file: str,
    realm: str,
    org_id: Optional[str],
    tenant_group_id: str,
    plan: OrganizationPlan,
) -> None:
    """Remove every member of the organization and its group that the plan does not name."""
    planned = {e.strip().lower() for e in plan.member_emails}
    if org_id:
        members = run_kcadm_json(compose_file, ["get", f"organizations/{org_id}/members", "-r", realm,
                                                "--fields", "id,email"]) or []
        for member in members if isinstance(members, list) else []:
            if not isinstance(member, dict) or not member.get("id"):
                continue
            if str(member.get("email") or "").strip().lower() in planned:
                continue
            run_command(build_kcadm_command(compose_file, ["delete", f"organizations/{org_id}/members/{member['id']}",
                                                           "-r", realm]))
            print(f"✔ Removed '{member.get('email') or member['id']}' from organization '{plan.name}'")
    if tenant_group_id:
        members = run_kcadm_json(compose_file, ["get", f"groups/{tenant_group_id}/members", "-r", realm,
                                                "--fields", "id,email"]) or []
        for member in members if isinstance(members, list) else []:
            if not isinstance(member, dict) or not member.get("id"):
                continue
            if str(member.get("email") or "").strip().lower() in planned:
                continue
            run_command(build_kcadm_command(compose_file, ["delete", f"users/{member['id']}/groups/{tenant_group_id}",
                                                           "-r", realm]))
            print(f"✔ Removed '{member.get('email') or member['id']}' from group '/orgs/{plan.name}'")


def ensure_organization_scope(compose_file: str, realm: str, client_id: str) -> None:
    """
    Ensure the `organization` client scope exists, has the membership mapper,
    and is attached to the Motet demo client + realm defaults so OAuth tokens
    emit the canonical organization claim.
    """
    scope = _find_client_scope(compose_file, realm, "organization")
    scope_id = scope.get("id") if scope else None

    if not scope_id:
        print("➕ Creating 'organization' client scope")
        create_cmd = build_kcadm_command(
            compose_file,
            [
                "create",
                "client-scopes",
                "-r",
                realm,
                "-s",
                "name=organization",
                "-s",
                "description=Organization metadata claim",
                "-s",
                "protocol=openid-connect",
                "-s",
                "attributes.\"include.in.token.scope\"=true",
                "-s",
                "attributes.\"display.on.consent.screen\"=false",
            ],
        )
        run_command(create_cmd)
        scope = _find_client_scope(compose_file, realm, "organization")
        scope_id = scope.get("id") if scope else None

    if not scope_id:
        raise RuntimeError("Unable to create or locate 'organization' client scope")

    _ensure_org_scope_mapper(compose_file, realm, scope_id)
    _ensure_org_group_mapper(compose_file, realm, scope_id)
    _ensure_scope_in_client(compose_file, realm, client_id, "organization")
    _ensure_scope_in_realm_defaults(compose_file, realm, "organization")
    print("✔ 'organization' client scope ensured")


def _ensure_org_group_mapper(compose_file: str, realm: str, scope_id: str) -> None:
    """Ensure the organization-group mapper is on the `organization` scope.

    With it the `organization` claim names each organization's own groups:
    `{"acme": {"groups": ["/roles/tenant-admin"]}}`, paths relative to the
    organization. It only works beside the membership mapper, in one scope.
    """
    protocol_mapper = "oidc-organization-group-membership-mapper"
    desired_config = {
        "access.token.claim": "true",
        "id.token.claim": "true",
        "userinfo.token.claim": "true",
        "introspection.token.claim": "true",
        # Roles are group names; a group's realm or client role mappings are not Motet roles.
        "addGroupRoleMappings": "false",
    }
    path = f"client-scopes/{scope_id}/protocol-mappers/models"
    mappers = wait_for_kcadm_json(
        compose_file, ["get", path, "-r", realm], description=f"Protocol mappers for client scope {scope_id}",
    )
    mapper = next(
        (m for m in (mappers if isinstance(mappers, list) else []) if m.get("protocolMapper") == protocol_mapper),
        None,
    )
    config_args = [item for key, value in desired_config.items() for item in ("-s", f'config."{key}"={value}')]
    if mapper:
        if all(mapper.get("config", {}).get(key) == value for key, value in desired_config.items()):
            return
        print("♻ Updating organization group mapper configuration")
        run_command(build_kcadm_command(
            compose_file, ["update", f"{path}/{mapper.get('id')}", "-r", realm] + config_args,
        ))
        return
    print("➕ Adding organization group mapper to scope")
    run_command(build_kcadm_command(
        compose_file,
        ["create", path, "-r", realm, "-s", "name=organization-groups", "-s", "protocol=openid-connect",
         "-s", f"protocolMapper={protocol_mapper}"] + config_args,
    ))


def ensure_audience_scope(
    compose_file: str,
    realm: str,
    client_id: str,
    audience: str,
) -> None:
    """
    Ensure the `audience` client scope exists and includes a mapper so access tokens
    carry the configured audience (aud) claim for the Motet client.
    """
    scope = _find_client_scope(compose_file, realm, "audience")
    scope_id = scope.get("id") if scope else None

    if not scope_id:
        print("➕ Creating 'audience' client scope")
        create_cmd = build_kcadm_command(
            compose_file,
            [
                "create",
                "client-scopes",
                "-r",
                realm,
                "-s",
                "name=audience",
                "-s",
                "description=Audience claim for access tokens",
                "-s",
                "protocol=openid-connect",
                "-s",
                "attributes.\"include.in.token.scope\"=true",
                "-s",
                "attributes.\"display.on.consent.screen\"=false",
            ],
        )
        run_command(create_cmd)
        scope = _find_client_scope(compose_file, realm, "audience")
        scope_id = scope.get("id") if scope else None

    if not scope_id:
        raise RuntimeError("Unable to create or locate 'audience' client scope")

    _ensure_audience_scope_mapper(compose_file, realm, scope_id, audience)
    _ensure_scope_in_client(compose_file, realm, client_id, "audience")
    print("✔ 'audience' client scope ensured")


def _ensure_audience_scope_mapper(
    compose_file: str,
    realm: str,
    scope_id: str,
    audience: str,
) -> None:
    """
    Ensure the OIDC audience mapper exists on the client scope.
    """
    mappers = wait_for_kcadm_json(
        compose_file,
        [
            "get",
            f"client-scopes/{scope_id}/protocol-mappers/models",
            "-r",
            realm,
        ],
        description=f"Protocol mappers for client scope {scope_id}",
    )
    mapper_list: List[Dict[str, Any]] = mappers if isinstance(mappers, list) else []
    mapper = next(
        (
            candidate
            for candidate in mapper_list
            if candidate.get("protocolMapper") == "oidc-audience-mapper"
        ),
        None,
    )

    desired_config = {
        "included.client.audience": audience,
        "id.token.claim": "false",
        "access.token.claim": "true",
    }

    if mapper:
        mapper_id = mapper.get("id")
        needs_update = any(
            mapper.get("config", {}).get(k) != v for k, v in desired_config.items()
        )
        if not needs_update:
            return
        print("♻ Updating audience mapper configuration")
        cmd = build_kcadm_command(
            compose_file,
            [
                "update",
                f"client-scopes/{scope_id}/protocol-mappers/models/{mapper_id}",
                "-r",
                realm,
            ]
            + [
                item
                for kv in desired_config.items()
                for item in ("-s", f'config."{kv[0]}"={kv[1]}')
            ],
        )
        try:
            run_command(cmd)
            return
        except RuntimeError as exc:
            print(
                f"⚠️  Mapper update failed ({exc}); deleting and recreating mapper instead"
            )
            delete_cmd = build_kcadm_command(
                compose_file,
                [
                    "delete",
                    f"client-scopes/{scope_id}/protocol-mappers/models/{mapper_id}",
                    "-r",
                    realm,
                ],
            )
            run_command(delete_cmd)

    print("➕ Adding audience mapper to scope")
    cmd = build_kcadm_command(
        compose_file,
        [
            "create",
            f"client-scopes/{scope_id}/protocol-mappers/models",
            "-r",
            realm,
            "-s",
            "name=audience",
            "-s",
            "protocol=openid-connect",
            "-s",
            "protocolMapper=oidc-audience-mapper",
        ]
        + [
            item
            for kv in desired_config.items()
            for item in ("-s", f'config."{kv[0]}"={kv[1]}')
        ],
    )
    run_command(cmd)


def ensure_subject_mapper(compose_file: str, realm: str, client_id: str) -> None:
    """
    Ensure the access token contains a stable subject (sub) claim by mapping the
    Keycloak user ID into the access token for the specified client.
    """
    clients = run_kcadm_json(
        compose_file,
        [
            "get",
            "clients",
            "-r",
            realm,
            "-q",
            f"clientId={client_id}",
        ],
    )
    if not isinstance(clients, list) or not clients:
        raise RuntimeError(f"Client '{client_id}' not found in realm {realm}")
    client_uuid = clients[0].get("id")

    mappers = wait_for_kcadm_json(
        compose_file,
        [
            "get",
            f"clients/{client_uuid}/protocol-mappers/models",
            "-r",
            realm,
        ],
        description=f"Protocol mappers for client {client_id}",
    )
    mapper_list: List[Dict[str, Any]] = mappers if isinstance(mappers, list) else []
    mapper = next(
        (
            candidate
            for candidate in mapper_list
            if candidate.get("name") == "subject"
            or candidate.get("config", {}).get("claim.name") == "sub"
        ),
        None,
    )

    desired_config = {
        "user.attribute": "id",
        "claim.name": "sub",
        "jsonType.label": "String",
        "id.token.claim": "true",
        "access.token.claim": "true",
        "userinfo.token.claim": "true",
        "introspection.token.claim": "true",
    }

    if mapper:
        mapper_id = mapper.get("id")
        needs_update = any(
            mapper.get("config", {}).get(k) != v for k, v in desired_config.items()
        )
        if not needs_update:
            return
        print("♻ Updating subject mapper configuration")
        config_args = [
            item
            for kv in desired_config.items()
            for item in (
                "-s",
                (
                    f'config."{kv[0]}"={kv[1]}'
                    if "." in kv[0]
                    else f"config.{kv[0]}={kv[1]}"
                ),
            )
        ]
        cmd = build_kcadm_command(
            compose_file,
            [
                "update",
                f"clients/{client_uuid}/protocol-mappers/models/{mapper_id}",
                "-r",
                realm,
                "-s",
                "name=subject",
                "-s",
                "protocol=openid-connect",
                "-s",
                "protocolMapper=oidc-usermodel-property-mapper",
            ]
            + config_args,
        )
        try:
            run_command(cmd)
            return
        except RuntimeError as exc:
            print(
                f"⚠️  Subject mapper update failed ({exc}); deleting and recreating mapper instead"
            )
            delete_cmd = build_kcadm_command(
                compose_file,
                [
                    "delete",
                    f"clients/{client_uuid}/protocol-mappers/models/{mapper_id}",
                    "-r",
                    realm,
                ],
            )
            run_command(delete_cmd)

    print("➕ Adding subject mapper to client")
    config_args = [
        item
        for kv in desired_config.items()
        for item in (
            "-s",
            (
                f'config."{kv[0]}"={kv[1]}'
                if "." in kv[0]
                else f"config.{kv[0]}={kv[1]}"
            ),
        )
    ]
    cmd = build_kcadm_command(
        compose_file,
        [
            "create",
            f"clients/{client_uuid}/protocol-mappers/models",
            "-r",
            realm,
            "-s",
            "name=subject",
            "-s",
            "protocol=openid-connect",
            "-s",
            "protocolMapper=oidc-usermodel-property-mapper",
        ]
        + config_args,
    )
    run_command(cmd)


def ensure_roles_mapper(compose_file: str, realm: str, client_id: str) -> None:
    """
    Ensure realm roles are included in tokens under the `roles` claim. Motet
    reads only the platform role (`motet-admin`) from it.
    """
    _ensure_client_mapper(
        compose_file,
        realm,
        client_id,
        name="roles",
        protocol_mapper="oidc-usermodel-realm-role-mapper",
        desired_config={
            "multivalued": "true",
            "claim.name": "roles",
            "jsonType.label": "String",
            "access.token.claim": "true",
            "id.token.claim": "true",
            "userinfo.token.claim": "true",
            "introspection.token.claim": "true",
            "role.prefix": "",
        },
    )


def ensure_groups_mapper(compose_file: str, realm: str, client_id: str) -> None:
    """
    Ensure the person's groups are included in tokens under the `groups` claim
    as full paths: the realm groups `/orgs/<org>` and below. Roles are not
    read from it; they come from each organization's own groups.
    """
    _ensure_client_mapper(
        compose_file,
        realm,
        client_id,
        name=GROUPS_CLAIM,
        protocol_mapper="oidc-group-membership-mapper",
        desired_config={
            "claim.name": GROUPS_CLAIM,
            "full.path": "true",
            "access.token.claim": "true",
            "id.token.claim": "true",
            "userinfo.token.claim": "true",
            "introspection.token.claim": "true",
        },
    )


def _ensure_client_mapper(
    compose_file: str,
    realm: str,
    client_id: str,
    *,
    name: str,
    protocol_mapper: str,
    desired_config: Dict[str, str],
) -> None:
    """Create or update the client's protocol mapper `name` to `desired_config`."""
    clients = run_kcadm_json(
        compose_file,
        [
            "get",
            "clients",
            "-r",
            realm,
            "-q",
            f"clientId={client_id}",
        ],
    )
    if not isinstance(clients, list) or not clients:
        raise RuntimeError(f"Client '{client_id}' not found in realm {realm}")
    client_uuid = clients[0].get("id")

    mappers = wait_for_kcadm_json(
        compose_file,
        [
            "get",
            f"clients/{client_uuid}/protocol-mappers/models",
            "-r",
            realm,
        ],
        description=f"Protocol mappers for client {client_id}",
    )
    mapper_list: List[Dict[str, Any]] = mappers if isinstance(mappers, list) else []
    claim_name = desired_config.get("claim.name")
    mapper = next(
        (
            candidate
            for candidate in mapper_list
            if candidate.get("name") == name
            or candidate.get("config", {}).get("claim.name") == claim_name
        ),
        None,
    )

    config_args = [
        item
        for kv in desired_config.items()
        for item in (
            "-s",
            (
                f'config."{kv[0]}"={kv[1]}'
                if "." in kv[0]
                else f"config.{kv[0]}={kv[1]}"
            ),
        )
    ]
    mapper_args = [
        "-s",
        f"name={name}",
        "-s",
        "protocol=openid-connect",
        "-s",
        f"protocolMapper={protocol_mapper}",
    ]

    if mapper:
        mapper_id = mapper.get("id")
        needs_update = mapper.get("protocolMapper") != protocol_mapper or any(
            mapper.get("config", {}).get(k) != v for k, v in desired_config.items()
        )
        if not needs_update:
            return
        print(f"♻ Updating {name} mapper configuration")
        cmd = build_kcadm_command(
            compose_file,
            [
                "update",
                f"clients/{client_uuid}/protocol-mappers/models/{mapper_id}",
                "-r",
                realm,
            ]
            + mapper_args
            + config_args,
        )
        try:
            run_command(cmd)
            return
        except RuntimeError as exc:
            print(
                f"⚠️  {name} mapper update failed ({exc}); deleting and recreating mapper instead"
            )
            delete_cmd = build_kcadm_command(
                compose_file,
                [
                    "delete",
                    f"clients/{client_uuid}/protocol-mappers/models/{mapper_id}",
                    "-r",
                    realm,
                ],
            )
            run_command(delete_cmd)

    print(f"➕ Adding {name} mapper to client")
    cmd = build_kcadm_command(
        compose_file,
        [
            "create",
            f"clients/{client_uuid}/protocol-mappers/models",
            "-r",
            realm,
        ]
        + mapper_args
        + config_args,
    )
    run_command(cmd)


def _find_client_scope(compose_file: str, realm: str, name: str) -> Optional[Dict[str, Any]]:
    scopes = run_kcadm_json(
        compose_file,
        [
            "get",
            "client-scopes",
            "-r",
            realm,
        ],
    )
    if isinstance(scopes, list):
        for scope in scopes:
            if scope.get("name") == name:
                return scope
    return None


def _ensure_org_scope_mapper(compose_file: str, realm: str, scope_id: str) -> None:
    """
    Ensure the OIDC organization membership mapper exists on the client scope.

    IMPORTANT:
        Keycloak stores protocol mapper config keys with dots (e.g. "claim.name")
        inside a flat string map. When using `kcadm.sh`, those keys must be sent
        as `config."claim.name"=...` (quoted) or Keycloak interprets them as
        nested JSON objects, which can lead to non-JSON error responses and
        `kcadm.sh` emitting `Cannot parse the JSON [unknown_error]`.
    """

    mappers = wait_for_kcadm_json(
        compose_file,
        [
            "get",
            f"client-scopes/{scope_id}/protocol-mappers/models",
            "-r",
            realm,
        ],
        description=f"Protocol mappers for client scope {scope_id}",
    )
    mapper_list: List[Dict[str, Any]] = mappers if isinstance(mappers, list) else []
    mapper = next(
        (
            candidate
            for candidate in mapper_list
            if candidate.get("protocolMapper") == "oidc-organization-membership-mapper"
        ),
        None,
    )

    # NOTE: protocol mapper config keys in Keycloak are literal strings like "claim.name".
    # When using kcadm, keys containing dots must be quoted (e.g. config."claim.name"=...),
    # otherwise they are interpreted as nested objects and Keycloak may return non-JSON errors.
    # The bare list of organization aliases (["acme", "demo-org"]): no ids or
    # attributes, so the token stays small for a person in many organizations.
    # Motet names organizations from its own tenant catalog.
    desired_config = {
        "claim.name": "organization",
        "jsonType.label": "String",
        "multivalued": "true",
        "id.token.claim": "true",
        "access.token.claim": "true",
        "userinfo.token.claim": "true",
        "introspection.token.claim": "true",
        "addOrganizationAttributes": "false",
        "addOrganizationId": "false",
    }

    def _config_cli_args(config: Dict[str, str]) -> List[str]:
        args: List[str] = []
        for key, value in config.items():
            # Keycloak expects a flat config map with dotted keys.
            args.extend(["-s", f'config."{key}"={value}'])
        return args

    if mapper:
        mapper_id = mapper.get("id")
        needs_update = any(
            mapper.get("config", {}).get(k) != v for k, v in desired_config.items()
        )
        if not needs_update:
            return
        print("♻ Updating organization membership mapper configuration")
        cmd = build_kcadm_command(
            compose_file,
            [
                "update",
                f"client-scopes/{scope_id}/protocol-mappers/models/{mapper_id}",
                "-r",
                realm,
            ]
            + [
                item
                for kv in desired_config.items()
                for item in ("-s", f'config."{kv[0]}"={kv[1]}')
            ],
        )
        try:
            run_command(cmd)
            return
        except RuntimeError as exc:
            print(
                f"⚠️  Mapper update failed ({exc}); deleting and recreating mapper instead"
            )
            delete_cmd = build_kcadm_command(
                compose_file,
                [
                    "delete",
                    f"client-scopes/{scope_id}/protocol-mappers/models/{mapper_id}",
                    "-r",
                    realm,
                ],
            )
            run_command(delete_cmd)

    print("➕ Adding organization membership mapper to scope")
    cmd = build_kcadm_command(
        compose_file,
        [
            "create",
            f"client-scopes/{scope_id}/protocol-mappers/models",
            "-r",
            realm,
            "-s",
            "name=organization",
            "-s",
            "protocol=openid-connect",
            "-s",
            "protocolMapper=oidc-organization-membership-mapper",
        ]
        + [
            item
            for kv in desired_config.items()
            for item in ("-s", f'config."{kv[0]}"={kv[1]}')
        ],
    )
    run_command(cmd)

    # Verify that the mapper is now present with the expected configuration.
    refreshed = wait_for_kcadm_json(
        compose_file,
        [
            "get",
            f"client-scopes/{scope_id}/protocol-mappers/models",
            "-r",
            realm,
        ],
        description=f"Protocol mappers for client scope {scope_id}",
    )
    refreshed_list: List[Dict[str, Any]] = (
        refreshed if isinstance(refreshed, list) else []
    )
    created = next(
        (
            candidate
            for candidate in refreshed_list
            if candidate.get("protocolMapper") == "oidc-organization-membership-mapper"
        ),
        None,
    )
    if not created:
        raise RuntimeError(
            "Organization membership mapper was not created; "
            "Keycloak may still be initializing."
        )


def _ensure_scope_in_client(
    compose_file: str, realm: str, client_id: str, scope_name: str
) -> None:
    clients = run_kcadm_json(
        compose_file,
        [
            "get",
            "clients",
            "-r",
            realm,
            "-q",
            f"clientId={client_id}",
        ],
    )
    if not isinstance(clients, list) or not clients:
        raise RuntimeError(f"Client '{client_id}' not found in realm {realm}")
    client = clients[0]
    client_uuid = client.get("id")
    scope = _find_client_scope(compose_file, realm, scope_name)
    if not scope:
        raise RuntimeError(f"Client scope '{scope_name}' not found in realm {realm}")
    scope_id = scope.get("id")

    existing = run_kcadm_json(
        compose_file,
        [
            "get",
            f"clients/{client_uuid}/default-client-scopes",
            "-r",
            realm,
        ],
    )
    if isinstance(existing, list) and any(
        scope_name == item.get("name") or scope_id == item.get("id") for item in existing
    ):
        return

    print(f"➕ Attaching '{scope_name}' scope to client '{client_id}'")
    cmd = build_kcadm_command(
        compose_file,
        [
            "update",
            f"clients/{client_uuid}/default-client-scopes/{scope_id}",
            "-r",
            realm,
            "-b",
            "{}",
        ],
    )
    run_command(cmd)


def _ensure_scope_in_realm_defaults(
    compose_file: str, realm: str, scope_name: str
) -> None:
    realm_cfg = run_kcadm_json(
        compose_file,
        [
            "get",
            f"realms/{realm}",
        ],
    ) or {}
    defaults = realm_cfg.get("defaultDefaultClientScopes") or []
    if scope_name in defaults:
        return
    print(f"➕ Adding '{scope_name}' to realm default client scopes")
    cmd = build_kcadm_command(
        compose_file,
        [
            "update",
            f"realms/{realm}",
            "-s",
            f"defaultDefaultClientScopes+={scope_name}",
        ],
    )
    run_command(cmd)

def _select_org(orgs: List[dict], name: str) -> Optional[dict]:
    for org in orgs:
        if org.get("name") == name or org.get("alias") == name:
            return org
    return None


def _create_organization_via_api(
    compose_file: str, realm: str, plan: OrganizationPlan
) -> Optional[str]:
    print(f"➕ Creating organization '{plan.name}' via API")
    args = [
        "create",
        "organizations",
        "-r",
        realm,
        "-s",
        f"name={plan.name}",
        "-s",
        f"alias={plan.name}",
        "-s",
        "enabled=true",
    ]
    attribute_fields = {}
    if plan.display_name:
        attribute_fields["displayName"] = plan.display_name
    if plan.description:
        attribute_fields["description"] = plan.description
    for key, value in attribute_fields.items():
        args += ["-s", f"attributes.{key}={json.dumps([value])}"]

    cmd = build_kcadm_command(compose_file, args)
    try:
        run_command(cmd)
    except RuntimeError as exc:
        print(
            f"✖ Failed to create organization '{plan.name}' via API: {exc}",
            file=sys.stderr,
        )
        return None

    refreshed = fetch_existing_orgs(compose_file, realm, plan.name)
    org = _select_org(refreshed, plan.name)
    return org.get("id") if org else None


def _ensure_org_attributes(
    compose_file: str, realm: str, org_id: str, plan: OrganizationPlan
) -> None:
    attributes_to_set = {}
    if plan.display_name:
        attributes_to_set["displayName"] = plan.display_name
    if plan.description:
        attributes_to_set["description"] = plan.description

    if not attributes_to_set:
        return

    current = _fetch_organization(compose_file, realm, org_id)
    current_attrs = current.get("attributes") or {}
    updates_needed: List[str] = []

    for key, value in attributes_to_set.items():
        desired = [value]
        existing = current_attrs.get(key)
        if existing != desired:
            updates_needed += ["-s", f"attributes.{key}={json.dumps(desired)}"]

    if not updates_needed:
        return

    cmd = build_kcadm_command(
        compose_file,
        [
            "update",
            f"organizations/{org_id}",
            "-r",
            realm,
            *updates_needed,
        ],
    )
    run_command(cmd)
    print(f"✔ Updated attributes for organization '{plan.name}'")


def _fetch_organization(compose_file: str, realm: str, org_id: str) -> dict:
    cmd = build_kcadm_command(
        compose_file,
        [
            "get",
            f"organizations/{org_id}",
            "-r",
            realm,
        ],
    )
    output = run_command(cmd, capture_output=True)
    try:
        data = json.loads(output or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}

def _organizations_api_missing(error: RuntimeError) -> bool:
    """Detect when the Keycloak build lacks the Organizations preview feature."""
    text = str(error)
    return "Resource not found" in text or "unrecognized feature" in text


def _ensure_group_fallback(compose_file: str, realm: str, plan: OrganizationPlan) -> None:
    """
    When the Organizations feature is unavailable, emulate the hierarchy via groups:
    /orgs/<slug>. This preserves compatibility with the org_hierarchy mappers.
    """
    print(
        f"⚠️  Organizations API unavailable. Falling back to group hierarchy for '{plan.name}'."
    )
    ensure_group_path(compose_file, realm, "/orgs")
    tenant_group_id = ensure_group_path(compose_file, realm, f"/orgs/{plan.name}")
    print(f"✔ Ensured group-backed tenant '/orgs/{plan.name}'")

    if plan.member_emails:
        _ensure_plan_members(
            compose_file=compose_file,
            realm=realm,
            org_id=None,
            tenant_group_id=tenant_group_id,
            tenant_group_path=f"/orgs/{plan.name}",
            member_emails=plan.member_emails,
        )
    _ensure_plan_roles(compose_file, realm, plan, None)
    if plan.exclusive:
        _remove_unplanned_members(
            compose_file=compose_file, realm=realm, org_id=None, tenant_group_id=tenant_group_id, plan=plan,
        )


def _ensure_plan_members(
    *,
    compose_file: str,
    realm: str,
    org_id: Optional[str],
    tenant_group_id: str,
    tenant_group_path: str,
    member_emails: List[str],
) -> None:
    """Ensure users are associated to the tenant group backing the organization.

    We model tenancy via group paths under `/orgs/<slug>`. While Keycloak Organizations provides
    a members API, adding existing realm users via that endpoint is not consistently supported
    across configurations. Group membership is the canonical, idempotent binding for the Motet stack.
    """
    for email in member_emails:
        user = _find_user_by_email(compose_file, realm, email)
        if not user:
            print(
                f"⚠️  User with email '{email}' not found in realm '{realm}'; skipping membership",
                file=sys.stderr,
            )
            continue
        user_id = user.get("id")
        if not user_id:
            continue

        # Prefer real Organization membership when possible (Keycloak 26.0.6+ expects the
        # member-add body to be the raw user id string, not an object).
        if org_id:
            _ensure_user_in_organization(
                compose_file=compose_file,
                realm=realm,
                org_id=org_id,
                user_id=user_id,
                user_email=email,
            )

        _ensure_user_in_group(
            compose_file=compose_file,
            realm=realm,
            user_id=user_id,
            group_id=tenant_group_id,
            group_path=tenant_group_path,
        )


def _ensure_user_in_organization(
    *,
    compose_file: str,
    realm: str,
    org_id: str,
    user_id: str,
    user_email: str,
) -> None:
    """Ensure the user is a member of the Keycloak Organization.

    Per upstream Keycloak discussions, POST /organizations/{id}/members expects the request body
    to be a JSON string containing the user id (e.g. "uuid") rather than an object.
    """
    # If already present, do nothing.
    existing = run_command(
        build_kcadm_command(
            compose_file,
            [
                "get",
                f"organizations/{org_id}/members",
                "-r",
                realm,
                "--fields",
                "id",
            ],
        ),
        capture_output=True,
    )
    try:
        members = json.loads(existing or "[]")
    except json.JSONDecodeError:
        members = []
    if isinstance(members, list) and any(
        isinstance(m, dict) and m.get("id") == user_id for m in members
    ):
        return

    # Add membership using raw string body.
    cmd = build_kcadm_command(
        compose_file,
        [
            "create",
            f"organizations/{org_id}/members",
            "-r",
            realm,
            "-h",
            "Content-Type=application/json",
            "-b",
            json.dumps(user_id),
        ],
    )
    try:
        run_command(cmd)
        print(f"✔ Added '{user_email}' to organization {org_id}")
    except RuntimeError as exc:
        # Don't fail bootstrap; group membership remains the canonical tenancy binding.
        print(
            f"⚠️  Failed to add '{user_email}' to organization {org_id}: {exc}",
            file=sys.stderr,
        )


def _find_user_by_email(compose_file: str, realm: str, email: str) -> Optional[dict]:
    """Return the first user matching the email in the given realm."""
    output = run_command(
        build_kcadm_command(
            compose_file,
            [
                "get",
                "users",
                "-r",
                realm,
                "-q",
                f"email={email}",
                "-q",
                "exact=true",
            ],
        ),
        capture_output=True,
    )
    try:
        data = json.loads(output or "[]")
        if isinstance(data, list) and data:
            return data[0]
        return None
    except json.JSONDecodeError:
        return None


def _ensure_user_in_group(
    *,
    compose_file: str,
    realm: str,
    user_id: str,
    group_id: str,
    group_path: str,
) -> None:
    """Ensure the given user is a member of the specified group."""
    if not group_id:
        return

    current = run_command(
        build_kcadm_command(
            compose_file,
            [
                "get",
                f"users/{user_id}/groups",
                "-r",
                realm,
                "--fields",
                "id,path",
            ],
        ),
        capture_output=True,
    )
    try:
        groups = json.loads(current or "[]")
    except json.JSONDecodeError:
        groups = []

    if isinstance(groups, list) and any(
        isinstance(g, dict) and g.get("id") == group_id for g in groups
    ):
        return

    # Joining a group is a PUT to /users/{id}/groups/{groupId} with an empty body.
    cmd = build_kcadm_command(
        compose_file,
        [
            "update",
            f"users/{user_id}/groups/{group_id}",
            "-r",
            realm,
            "-b",
            "{}",
        ],
    )
    run_command(cmd)
    print(f"✔ Added user {user_id} to group '{group_path}'")


def ensure_group_path(compose_file: str, realm: str, path: str) -> str:
    """
    Ensure a group path exists (e.g. /orgs/acme). Returns the final group's ID.
    """
    segments = [seg for seg in path.strip("/").split("/") if seg]
    if not segments:
        return ""

    parent_id: Optional[str] = None
    for segment in segments:
        existing = _find_child_group(compose_file, realm, parent_id, segment)
        if existing:
            parent_id = existing["id"]
            continue

        endpoint = "groups" if parent_id is None else f"groups/{parent_id}/children"
        cmd = build_kcadm_command(
            compose_file,
            [
                "create",
                endpoint,
                "-r",
                realm,
                "-s",
                f"name={segment}",
            ],
        )
        run_command(cmd)
        created = _find_child_group(compose_file, realm, parent_id, segment)
        if not created:
            raise RuntimeError(
                f"Failed to create group segment '{segment}' under parent '{parent_id}'."
            )
        parent_id = created["id"]

    return parent_id or ""


def _find_child_group(
    compose_file: str, realm: str, parent_id: Optional[str], name: str
) -> Optional[dict]:
    """Return the first child group matching the name under the given parent."""
    children = _list_child_groups(compose_file, realm, parent_id)
    for group in children:
        if group.get("name") == name:
            return group
    return None


def _list_child_groups(
    compose_file: str, realm: str, parent_id: Optional[str]
) -> List[dict]:
    """List groups at a given level (top-level when parent_id is None)."""
    if parent_id is None:
        cmd = build_kcadm_command(
            compose_file,
            [
                "get",
            "groups",
                "-r",
                realm,
                "--fields",
                "id,name,path",
            ],
        )
        output = run_command(cmd, capture_output=True)
        try:
            data = json.loads(output or "[]")
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    cmd = build_kcadm_command(
        compose_file,
        [
            "get",
            f"groups/{parent_id}/children",
            "-r",
            realm,
            "--fields",
            "id,name,path",
        ],
    )
    output = run_command(cmd, capture_output=True)
    try:
        data = json.loads(output or "[]")
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def ensure_realm_mail(compose_file: str, realm: str, *, host: str, port: str, sender: str, user: str = "",
                      password: str = "", starttls: bool = False, ssl: bool = False) -> None:
    """Set the realm's mail server: Keycloak sends invitation links (and its own account mail) through it."""
    settings = [
        "-s", f"smtpServer.host={host}", "-s", f"smtpServer.port={port}", "-s", f"smtpServer.from={sender}",
        "-s", f"smtpServer.auth={'true' if user else 'false'}",
        "-s", f"smtpServer.starttls={'true' if starttls else 'false'}",
        "-s", f"smtpServer.ssl={'true' if ssl else 'false'}",
    ]
    if user:
        settings += ["-s", f"smtpServer.user={user}", "-s", f"smtpServer.password={password}"]
    run_command(build_kcadm_command(compose_file, ["update", f"realms/{realm}"] + settings))
    print(f"✔ Realm mail goes through {host}:{port} as {sender}")


LANDING_CLIENT_ID = "motet-welcome"


def ensure_client_landing(compose_file: str, realm: str, app_url: str, client_id: str = LANDING_CLIENT_ID) -> None:
    """Ensure the client an accepted invitation lands on: the application's Chat Explorer.

    Keycloak sends a person who accepts an invitation to the home URL of the
    client the invitation names, and refuses when that client has more than
    one redirect URI (the invitation link carries none to choose by). The
    sign-in client has several, so invitations name this one: public, one
    redirect URI, no secret, and nothing signs in through it.
    """
    root = app_url.rstrip("/")
    settings = [
        "-s", "publicClient=true", "-s", "standardFlowEnabled=true", "-s", "directAccessGrantsEnabled=false",
        "-s", "implicitFlowEnabled=false", "-s", "serviceAccountsEnabled=false",
        "-s", f"rootUrl={root}", "-s", "baseUrl=/chat/", "-s", f'redirectUris=["{root}/*"]',
        "-s", "description=Where a person lands after accepting an invitation to an organization",
    ]
    client_uuid = _client_uuid(compose_file, realm, client_id)
    if client_uuid:
        run_command(build_kcadm_command(compose_file, ["update", f"clients/{client_uuid}", "-r", realm] + settings))
    else:
        run_command(build_kcadm_command(
            compose_file, ["create", "clients", "-r", realm, "-s", f"clientId={client_id}"] + settings,
        ))
    print(f"✔ Accepted invitations land on {root}/chat/ (client '{client_id}')")


PEOPLE_CLIENT_ID_DEFAULT = "motet-people"
PEOPLE_USER_SCOPES = ("view", "manage-group-membership")
PLATFORM_CLIENT_ID_DEFAULT = "motet-platform"
# Both accounts read and change organizations. The platform workers' sweep also changes a member's type and
# ends memberships, which needs the right to manage users. It holds that as a realm-management role, not as a
# fine-grained permission: a fine-grained `manage` permission for one account makes Keycloak refuse the
# other account's narrower `manage-group-membership`.
PEOPLE_REALM_ROLES = ("manage-organizations",)
PLATFORM_REALM_ROLES = ("manage-organizations", "manage-users")
# This script's fine-grained admin permissions: one per resource type and scope.
ADMIN_PERMISSION_PREFIX = "motet-"
ADMIN_API_SCOPE = "kc-admin-api"
ADMIN_PERMISSIONS_CLIENT = "admin-permissions"


def _client_uuid(compose_file: str, realm: str, client_id: str) -> Optional[str]:
    clients = run_kcadm_json(compose_file, ["get", "clients", "-r", realm, "-q", f"clientId={client_id}"])
    return clients[0].get("id") if isinstance(clients, list) and clients else None


def ensure_people_service_account(
    compose_file: str, realm: str, client_id: str, secret: str, *,
    description: str = "Motet's API changes an organization's people with this account",
    realm_roles: tuple = PEOPLE_REALM_ROLES,
) -> str:
    """Ensure a service account that works on organizations' people; its client's uuid.

    A confidential client with only a service account: the `kc-admin-api`
    scope (the Admin API answers 401 without it) and the realm-management
    roles in `realm_roles`, with the realm's fine-grained admin permissions
    turned on. What the API's account may do to users is written by
    `ensure_admin_permissions`.
    """
    client_uuid = _client_uuid(compose_file, realm, client_id)
    settings = [
        "-s", "publicClient=false", "-s", "serviceAccountsEnabled=true", "-s", "standardFlowEnabled=false",
        "-s", "directAccessGrantsEnabled=false", "-s", "implicitFlowEnabled=false", "-s", f"secret={secret}",
    ]
    if client_uuid:
        run_command(build_kcadm_command(compose_file, ["update", f"clients/{client_uuid}", "-r", realm] + settings))
    else:
        print(f"➕ Creating the people service account client '{client_id}'")
        run_command(build_kcadm_command(
            compose_file, ["create", "clients", "-r", realm, "-s", f"clientId={client_id}",
                           "-s", f"description={description}"] + settings,
        ))
        client_uuid = _client_uuid(compose_file, realm, client_id)
    if not client_uuid:
        raise RuntimeError(f"Client '{client_id}' was not created in realm {realm}")

    scope = _find_client_scope(compose_file, realm, ADMIN_API_SCOPE)
    if not scope or not scope.get("id"):
        raise RuntimeError(
            f"Client scope '{ADMIN_API_SCOPE}' not found; the people service account needs Keycloak 26.8.2 or newer"
        )
    run_command(build_kcadm_command(
        compose_file, ["update", f"clients/{client_uuid}/default-client-scopes/{scope['id']}", "-r", realm, "-b", "{}"],
    ))

    for role in realm_roles:
        run_command(build_kcadm_command(
            compose_file, ["add-roles", "-r", realm, "--uusername", f"service-account-{client_id}",
                           "--cclientid", "realm-management", "--rolename", role],
        ))

    run_command(build_kcadm_command(
        compose_file, ["update", f"realms/{realm}", "-s", "adminPermissionsEnabled=true"],
    ))
    print(f"✔ Service account '{client_id}' ensured")
    return str(client_uuid)


def ensure_admin_permissions(compose_file: str, realm: str, grants: Dict[str, Dict[str, Any]]) -> None:
    """Write the fine-grained admin permissions.

    `grants` is client uuid -> {"client_id": ..., "Users": scopes, "Groups": scopes}.
    One permission per resource type and scope, with one client policy that
    lists every account holding the scope. Admin permissions are unanimous:
    every permission on a scope, and every policy on a permission, must
    agree. So an account-per-permission or account-per-policy layout lets
    one account's grant veto the other's; a single policy that matches
    either account cannot. A permission or policy of this script's that
    nothing asks for any more is deleted.
    """
    permissions_uuid = _client_uuid(compose_file, realm, ADMIN_PERMISSIONS_CLIENT)
    if not permissions_uuid:
        raise RuntimeError(f"Client '{ADMIN_PERMISSIONS_CLIENT}' not found in realm {realm}")
    base = f"clients/{permissions_uuid}/authz/resource-server"

    def ours(kind: str) -> Dict[str, dict]:
        rows = run_kcadm_json(compose_file, ["get", f"{base}/{kind}", "-r", realm, "-q", "max=1000"])
        return {str(row.get("name")): row for row in rows if isinstance(row, dict)
                and str(row.get("name") or "").startswith(ADMIN_PERMISSION_PREFIX)} if isinstance(rows, list) else {}

    # (resource type, scope) -> the accounts that hold it
    holders: Dict[tuple, set] = {}
    for client_uuid, grant in grants.items():
        for resource_type in ("Users", "Groups"):
            for scope in grant.get(resource_type) or ():
                holders.setdefault((resource_type, scope), set()).add(client_uuid)

    def policy_name(clients: frozenset) -> str:
        return ADMIN_PERMISSION_PREFIX + "accounts-" + "+".join(sorted(grants[c]["client_id"] for c in clients))

    wanted_policies = {policy_name(frozenset(c)): sorted(c) for c in holders.values()}
    held_policies = {name: row for name, row in ours("policy").items() if row.get("type") == "client"}
    policy_ids: Dict[str, str] = {}
    for name, clients in wanted_policies.items():
        row = held_policies.get(name)
        if row:
            run_command(build_kcadm_command(
                compose_file, ["update", f"{base}/policy/client/{row['id']}", "-r", realm, "-b",
                               json.dumps({"id": row["id"], "name": name, "clients": clients})],
            ))
        else:
            run_command(build_kcadm_command(
                compose_file, ["create", f"{base}/policy/client", "-r", realm, "-b",
                               json.dumps({"name": name, "clients": clients})],
            ))
            row = {n: r for n, r in ours("policy").items() if r.get("type") == "client"}.get(name)
        if not row or not row.get("id"):
            raise RuntimeError(f"Admin permission policy '{name}' was not created")
        policy_ids[name] = str(row["id"])

    wanted = {
        f"{ADMIN_PERMISSION_PREFIX}{resource_type.lower()}-{scope}": {
            "resourceType": resource_type, "scopes": [scope], "policies": [policy_ids[policy_name(frozenset(clients))]],
        }
        for (resource_type, scope), clients in holders.items()
    }
    held = {name: row for name, row in ours("permission").items()}
    for name, row in held.items():
        if name not in wanted:
            run_command(build_kcadm_command(compose_file, ["delete", f"{base}/permission/scope/{row['id']}", "-r", realm]))
            print(f"✔ Removed the admin permission '{name}'")
    for name, body in wanted.items():
        if name in held:
            run_command(build_kcadm_command(
                compose_file, ["update", f"{base}/permission/scope/{held[name]['id']}", "-r", realm, "-b",
                               json.dumps({**body, "name": name, "id": held[name]["id"]})],
            ))
        else:
            run_command(build_kcadm_command(
                compose_file, ["create", f"{base}/permission/scope", "-r", realm, "-b", json.dumps({**body, "name": name})],
            ))
    for name, row in held_policies.items():
        if name not in wanted_policies:
            run_command(build_kcadm_command(compose_file, ["delete", f"{base}/policy/{row['id']}", "-r", realm]))
    print(f"✔ Admin permissions ensured for {len(grants)} service account(s)")


def parse_org_argument(raw: str) -> OrganizationPlan:
    """
    Parse an --org value formatted as slug:Display Name:Description.
    Description is optional and may be omitted.
    """
    parts = raw.split(":")
    if len(parts) < 2:
        raise argparse.ArgumentTypeError(
            "--org expects 'slug:Display Name[:Description]'"
        )
    name = parts[0].strip()
    display_name = parts[1].strip()
    description = parts[2].strip() if len(parts) > 2 else None
    if not name or not display_name:
        raise argparse.ArgumentTypeError("Organization slug and display name are required")
    return OrganizationPlan(name=name, display_name=display_name, description=description)


def staff_orgs(admin_email: str) -> List[OrganizationPlan]:
    """The two organizations every stack has: ``operator``, which staff sign in to, and ``platform``, with no people."""
    return [
        OrganizationPlan(
            name="operator",
            display_name="Motet Operator",
            description="The organization platform staff sign in to.",
            member_emails=[admin_email],
        ),
        OrganizationPlan(
            name="platform",
            display_name="Motet Platform",
            description="The platform's own state and system work; no people.",
            member_emails=[],
            exclusive=True,
        ),
    ]


def default_orgs() -> List[OrganizationPlan]:
    """The local stack's organizations: the sample ``acme`` with its sample accounts, and the staff ones."""
    acme_user, acme_admin = SAMPLE_ACCOUNTS[1]["email"], SAMPLE_ACCOUNTS[2]["email"]
    return [
        OrganizationPlan(
            name="acme",
            display_name="Acme",
            description="Sample Keycloak organization used by acme-user.",
            member_emails=[acme_user, acme_admin],
            role_members={TENANT_ADMIN_ROLE: [acme_admin]},
        ),
        *staff_orgs(SAMPLE_ACCOUNTS[0]["email"]),
    ]


def ensure_sample_accounts(compose_file: str, realm: str) -> None:
    """Add the sample accounts the realm lacks, as a realm import would (an existing one is left as it is)."""
    body = json.dumps({"ifResourceExists": "SKIP", "users": SAMPLE_ACCOUNTS})
    run_command(build_kcadm_command(compose_file, ["create", "partialImport", "-r", realm, "-b", body]),
                capture_output=True)
    print(f"✔ Sample accounts present: {', '.join(a['username'] for a in SAMPLE_ACCOUNTS)}")


def ensure_first_admin(compose_file: str, realm: str, email: str) -> Optional[str]:
    """A hosted stack's first platform admin: the account, with the realm role ``motet-admin``, and no password of ours.

    Returns the account's id while it has no password (it is mailed a link
    to set one), else None. An existing account keeps everything it has.
    """
    user = _find_user_by_email(compose_file, realm, email)
    if not user:
        run_command(build_kcadm_command(compose_file, [
            "create", "users", "-r", realm, "-s", f"username={email}", "-s", f"email={email}",
            "-s", "emailVerified=true", "-s", "enabled=true",
        ]))
        user = _find_user_by_email(compose_file, realm, email)
        if not user:
            raise RuntimeError(f"the first platform admin {email} was not created")
        print(f"✔ Created the first platform admin {email}")
    user_id = str(user["id"])
    run_command(build_kcadm_command(compose_file, [
        "add-roles", "-r", realm, "--uid", user_id, "--rolename", PLATFORM_ADMIN_ROLE,
    ]))
    credentials = run_kcadm_json(compose_file, ["get", f"users/{user_id}/credentials", "-r", realm]) or []
    return None if any(c.get("type") == "password" for c in credentials) else user_id


def send_first_admin_link(compose_file: str, realm: str, user_id: str, email: str) -> None:
    """Mail the first platform admin a link to set their own password (valid ``FIRST_ADMIN_LINK_SECONDS``)."""
    run_command(build_kcadm_command(compose_file, [
        "update", f"users/{user_id}/execute-actions-email", "-r", realm,
        "-q", f"lifespan={FIRST_ADMIN_LINK_SECONDS}", "-b", '["UPDATE_PASSWORD"]',
    ]))
    print(f"✔ Mailed {email} a link to set the first platform admin's password "
          f"(valid {FIRST_ADMIN_LINK_SECONDS // 3600} h; after that, 'Forgot password' on the sign-in page)")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bootstrap Keycloak organizations for the Motet."
    )
    parser.add_argument(
        "--compose-file",
        default="docker-compose.distributed.yml",
        help="Path to the docker-compose file that defines the keycloak service.",
    )
    parser.add_argument(
        "--server",
        default="http://localhost:8080",
        help="External Keycloak URL used by kcadm (default: %(default)s).",
    )
    parser.add_argument(
        "--admin-realm",
        default="master",
        help="Realm used for administrative login (default: %(default)s).",
    )
    parser.add_argument(
        "--realm",
        default="motet",
        help="Target realm that will own the organizations (default: %(default)s).",
    )
    parser.add_argument(
        "--user",
        default=os.getenv("KEYCLOAK_ADMIN", "admin"),
        help="Keycloak admin username (default: KEYCLOAK_ADMIN env or 'admin').",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("KEYCLOAK_ADMIN_PASSWORD", "admin"),
        help="Keycloak admin password (default: KEYCLOAK_ADMIN_PASSWORD env or 'admin').",
    )
    parser.add_argument(
        "--org",
        action="append",
        type=parse_org_argument,
        help="Additional organization definition formatted as slug:Display[:Description]. "
        "May be provided multiple times.",
    )
    parser.add_argument(
        "--no-compose",
        action="store_true",
        help="Run kcadm directly (useful when already inside the Keycloak container).",
    )
    parser.add_argument(
        "--kcadm-path",
        default=DIRECT_KCADM_PATH_DEFAULT,
        help="Path to kcadm.sh when --no-compose is used (default: %(default)s).",
    )
    parser.add_argument(
        "--compose-binary",
        default=COMPOSE_BINARY_DEFAULT,
        help="docker compose binary to use when shelling into Keycloak (default: %(default)s).",
    )
    parser.add_argument("--smtp-host", default=os.getenv("MOTET_SMTP_HOST", ""),
                        help="Mail server Keycloak sends invitations through; without one the realm's mail is left alone")
    parser.add_argument("--smtp-port", default=os.getenv("MOTET_SMTP_PORT", "587"), help="Its port")
    parser.add_argument("--smtp-from", default=os.getenv("MOTET_SMTP_FROM", ""),
                        help="The address invitations come from")
    parser.add_argument("--smtp-user", default=os.getenv("MOTET_SMTP_USER", ""),
                        help="Mail server login; none means no authentication")
    parser.add_argument("--smtp-password", default=os.getenv("MOTET_SMTP_PASSWORD", ""),
                        help="Mail server password")
    parser.add_argument("--smtp-starttls", action="store_true",
                        default=os.getenv("MOTET_SMTP_STARTTLS", "").lower() in ("1", "true", "yes"),
                        help="Use STARTTLS")
    parser.add_argument("--smtp-ssl", action="store_true",
                        default=os.getenv("MOTET_SMTP_SSL", "").lower() in ("1", "true", "yes"),
                        help="Use TLS from the start")
    parser.add_argument("--app-url", default=os.getenv("MOTET_KEYCLOAK_APP_URL", ""),
                        help="The application's public URL; a person who accepts an invitation lands there")
    parser.add_argument(
        "--platform-client-id",
        default=os.getenv("MOTET_KEYCLOAK_PLATFORM_CLIENT_ID", PLATFORM_CLIENT_ID_DEFAULT),
        help="Client id of the service account the platform workers' people sweep signs in with",
    )
    parser.add_argument(
        "--platform-client-secret",
        default=os.getenv("MOTET_KEYCLOAK_PLATFORM_CLIENT_SECRET", ""),
        help="Its secret; without one the account is not set up and the sweep does not run",
    )
    parser.add_argument(
        "--people-client-id",
        default=os.getenv("MOTET_KEYCLOAK_PEOPLE_CLIENT_ID", PEOPLE_CLIENT_ID_DEFAULT),
        help="Client id of the service account Motet's API changes people with",
    )
    parser.add_argument(
        "--people-client-secret",
        default=os.getenv("MOTET_KEYCLOAK_PEOPLE_CLIENT_SECRET", ""),
        help="Its secret; without one the service account is not set up",
    )
    parser.add_argument(
        "--hosted",
        action="store_true",
        help="A hosted stack: no sample organization; the first platform admin (--first-admin-email) is made "
        "with no password and mailed a link to set one (needs the realm's mail)",
    )
    parser.add_argument("--first-admin-email", default=os.getenv("MOTET_FIRST_ADMIN_EMAIL", ""),
                        help="With --hosted: the first platform admin's address (default MOTET_FIRST_ADMIN_EMAIL)")
    parser.add_argument(
        "--skip-scope-setup",
        action="store_true",
        help="Skip ensuring client scopes/mappers (useful when realm import already configured).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    global USE_DIRECT_KCADM, DIRECT_KCADM_PATH, COMPOSE_COMMAND
    USE_DIRECT_KCADM = args.no_compose
    DIRECT_KCADM_PATH = args.kcadm_path
    COMPOSE_COMMAND = shlex.split(args.compose_binary)

    if args.hosted and not (args.first_admin_email and args.smtp_host):
        print("✖ A hosted stack needs its first platform admin's address (MOTET_FIRST_ADMIN_EMAIL) and a mail server "
              "(MOTET_SMTP_HOST) to send them a link to set their password", file=sys.stderr)
        sys.exit(1)
    plans = staff_orgs(args.first_admin_email) if args.hosted else default_orgs()
    if args.org:
        plans.extend(args.org)

    try:
        login(
            compose_file=args.compose_file,
            server=args.server,
            admin_realm=args.admin_realm,
            username=args.user,
            password=args.password,
        )
    except RuntimeError as exc:
        print(f"✖ Failed to authenticate with kcadm: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        wait_for_realm_ready(args.compose_file, args.realm)
    except RuntimeError as exc:
        print(f"✖ Realm '{args.realm}' not ready: {exc}", file=sys.stderr)
        sys.exit(1)

    # Ensure the motet realm has Organizations enabled before any org API calls.
    try:
        ensure_organizations_enabled(args.compose_file, args.realm)
    except RuntimeError as exc:
        print(f"✖ Failed to enable Organizations for realm '{args.realm}': {exc}", file=sys.stderr)
        sys.exit(1)

    # Token times decide how long a sign-in lasts: a failure stops the bootstrap.
    try:
        ensure_token_times(args.compose_file, args.realm)
    except RuntimeError as exc:
        print(f"✖ Failed to set token times for realm '{args.realm}': {exc}", file=sys.stderr)
        sys.exit(1)

    # The sign-in pages are cosmetic: a failure here is reported and the bootstrap goes on.
    try:
        ensure_login_theme(args.compose_file, args.realm)
    except RuntimeError as exc:
        print(f"⚠ Could not set the login theme for realm '{args.realm}': {exc}", file=sys.stderr)

    # A hosted stack's realms face strangers: HTTPS outside private addresses, lockout, a password policy.
    if args.hosted:
        try:
            ensure_realm_settings(args.compose_file, args.realm, HOSTED_REALM_SECURITY)
            ensure_realm_settings(args.compose_file, args.admin_realm, HOSTED_ADMIN_REALM_SECURITY)
        except RuntimeError as exc:
            print(f"✖ Failed to secure the realms: {exc}", file=sys.stderr)
            sys.exit(1)

    if not args.skip_scope_setup:
        try:
            ensure_organization_scope(
                compose_file=args.compose_file,
                realm=args.realm,
                client_id="motet-ai-stack",
            )
            ensure_audience_scope(
                compose_file=args.compose_file,
                realm=args.realm,
                client_id="motet-ai-stack",
                audience="motet-ai-stack",
            )
            ensure_subject_mapper(
                compose_file=args.compose_file,
                realm=args.realm,
                client_id="motet-ai-stack",
            )
            ensure_roles_mapper(
                compose_file=args.compose_file,
                realm=args.realm,
                client_id="motet-ai-stack",
            )
            ensure_groups_mapper(
                compose_file=args.compose_file,
                realm=args.realm,
                client_id="motet-ai-stack",
            )
            ensure_device_grant(args.compose_file, args.realm, "motet-ai-stack")
        except RuntimeError as exc:
            print(f"✖ Failed to ensure client scopes: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        print("⏭ Skipping organization client scope setup per --skip-scope-setup flag")

    # People before organizations, so the plans find their members.
    first_admin_id: Optional[str] = None
    try:
        if args.hosted:
            first_admin_id = ensure_first_admin(args.compose_file, args.realm, args.first_admin_email)
        else:
            ensure_sample_accounts(args.compose_file, args.realm)
    except RuntimeError as exc:
        print(f"✖ Failed to ensure the stack's accounts: {exc}", file=sys.stderr)
        sys.exit(1)

    for plan in plans:
        try:
            ensure_organization(args.compose_file, args.realm, plan)
        except RuntimeError as exc:
            print(f"✖ Failed to ensure organization '{plan.name}': {exc}", file=sys.stderr)
            sys.exit(1)

    try:
        if args.smtp_host:
            if not args.smtp_from:
                raise RuntimeError("--smtp-from (MOTET_SMTP_FROM) is needed with a mail server")
            ensure_realm_mail(
                args.compose_file, args.realm, host=args.smtp_host, port=str(args.smtp_port), sender=args.smtp_from,
                user=args.smtp_user, password=args.smtp_password, starttls=args.smtp_starttls, ssl=args.smtp_ssl,
            )
        if args.app_url:
            ensure_client_landing(args.compose_file, args.realm, args.app_url)
    except RuntimeError as exc:
        print(f"✖ Failed to set up invitations (mail, landing page): {exc}", file=sys.stderr)
        sys.exit(1)

    # Each run mails the first platform admin again until they have set a password.
    if first_admin_id:
        try:
            send_first_admin_link(args.compose_file, args.realm, first_admin_id, args.first_admin_email)
        except RuntimeError as exc:
            print(f"✖ Failed to mail the first platform admin's link: {exc}", file=sys.stderr)
            sys.exit(1)

    # The service accounts. Only the API's holds fine-grained permissions; the platform's holds realm roles.
    grants: Dict[str, Dict[str, Any]] = {}
    try:
        if args.people_client_secret:
            client_uuid = ensure_people_service_account(
                args.compose_file, args.realm, args.people_client_id, args.people_client_secret,
            )
            grants[client_uuid] = {"client_id": args.people_client_id, "Users": PEOPLE_USER_SCOPES}
        else:
            print("⏭ No people service account secret given; Motet's People API stays read only")
        if args.platform_client_secret:
            ensure_people_service_account(
                args.compose_file, args.realm, args.platform_client_id, args.platform_client_secret,
                description="Motet's platform workers keep organizations' memberships in order with this account",
                realm_roles=PLATFORM_REALM_ROLES,
            )
        else:
            print("⏭ No platform service account secret given; the people sweep does not run")
        if grants:
            ensure_admin_permissions(args.compose_file, args.realm, grants)
    except RuntimeError as exc:
        print(f"✖ Failed to ensure the service accounts: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        move_realm_role_groups(args.compose_file, args.realm)
    except RuntimeError as exc:
        print(f"✖ Failed to move realm role groups into their organizations: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        retire_realm_tenant_admin(args.compose_file, args.realm)
    except RuntimeError as exc:
        print(f"✖ Failed to retire the realm role '{TENANT_ADMIN_ROLE}': {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

