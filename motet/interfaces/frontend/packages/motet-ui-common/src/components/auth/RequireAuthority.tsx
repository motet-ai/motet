/**
 * Motet - Motet UI Common - RequireAuthority
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Page-level gate on what the signed-in principal may do, as
 *     GET /api/v1/identity/me reports it: a platform admin (motet-admin in
 *     the operator organization) or the organization's admin (tenant-admin, or a
 *     platform admin). The refusal text says "organization", the
 *     customer's word for a tenant. Renders children when the principal has the
 *     authority the page needs; otherwise the fallback (default: a 403
 *     result naming the role, and why a role the principal holds was
 *     ignored).
 *
 * Usage:
 *     const authority = authorityFromIdentity(await getIdentity());
 *     <RequireAuthority need="tenant" authority={authority}>
 *       <VaultPage />
 *     </RequireAuthority>
 *
 * Notes:
 *     - The server decides; these flags only hide what the API would refuse.
 *       Nothing here matches role strings.
 */
import React from "react";
import { Result } from "antd";

export interface IgnoredRole {
  role: string;
  reason: string;
}

export interface Authority {
  /** motet-admin in the operator organization: acts across every tenant */
  platformAdmin: boolean;
  /** Administers its own tenant (tenant-admin, or a platform admin) */
  tenantAdmin: boolean;
  /** Roles held that have no effect here, each with the reason */
  ignoredRoles: IgnoredRole[];
}

export const NO_AUTHORITY: Authority = { platformAdmin: false, tenantAdmin: false, ignoredRoles: [] };

/** The authority in a GET /api/v1/identity/me response (missing fields grant nothing). */
export function authorityFromIdentity(
  identity:
    | { is_platform_admin?: boolean | null; is_tenant_admin?: boolean | null; ignored_roles?: IgnoredRole[] | null }
    | null
    | undefined,
): Authority {
  if (!identity) {
    return NO_AUTHORITY;
  }
  const platformAdmin = identity.is_platform_admin === true;
  return {
    platformAdmin,
    tenantAdmin: platformAdmin || identity.is_tenant_admin === true,
    ignoredRoles: Array.isArray(identity.ignored_roles) ? identity.ignored_roles : [],
  };
}

export type AuthorityNeed = "platform" | "tenant";

export function hasAuthority(authority: Authority, need: AuthorityNeed): boolean {
  return need === "platform" ? authority.platformAdmin : authority.tenantAdmin;
}

export interface RequireAuthorityProps {
  need: AuthorityNeed;
  authority: Authority;
  children: React.ReactNode;
  fallback?: React.ReactNode;
}

export function RequireAuthority({ need, authority, children, fallback }: RequireAuthorityProps) {
  if (hasAuthority(authority, need)) {
    return <>{children}</>;
  }
  if (fallback !== undefined) {
    return <>{fallback}</>;
  }
  const wanted =
    need === "platform"
      ? "This page needs the platform role (motet-admin in the operator organization)."
      : "This page needs your organization's administrator role.";
  const ignored = authority.ignoredRoles.map((item) => item.reason).filter(Boolean);
  return (
    <Result
      status="403"
      title="Not authorized"
      subTitle={ignored.length ? `${wanted} ${ignored.join(" ")}` : wanted}
    />
  );
}
