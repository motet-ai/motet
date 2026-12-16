/**
 * Motet - Ops Dashboard - Actor Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     Who the signed-in actor is, from GET /api/v1/identity/me (its own
 *     tenant, whether it is the tenant's admin or a platform admin), and
 *     the organization the Bundles tabs act on: the one in the header's
 *     scope, else the actor's own unless it is a platform admin (who then
 *     has none until it picks one).
 *
 * Usage:
 *     const actor = useActor();
 *     const { actor, scopeTenant, targetTenant } = useDeployTarget(scope);
 *
 * Notes:
 *     - Until the identity loads, or when it cannot be read, the actor
 *       counts as an admin with no tenant: the API decides, and its
 *       message is shown.
 *     - Tenant ids are trimmed and lower case.
 */
import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { IDENTITY_QUERY_KEY, fetchIdentity } from "../api/deploy";
import type { Scope } from "./useScope";

export interface Actor {
  loaded: boolean;
  /** The tenant's admin (tenant-admin, or a platform admin). */
  isAdmin: boolean;
  /** A platform admin (motet-admin in the operator organization): acts for any tenant. */
  isPlatform: boolean;
  /** The actor's own tenant, lower case; null when the identity has none. */
  tenantId: string | null;
}

/** Who the actor is, from GET /api/v1/identity/me. */
export function useActor(): Actor {
  const identity = useQuery({ queryKey: IDENTITY_QUERY_KEY, queryFn: fetchIdentity, staleTime: 5 * 60 * 1000, retry: 1 });
  return useMemo<Actor>(() => {
    if (!identity.data) {
      // Unknown identity: let the API decide, and show its message.
      return { loaded: !identity.isLoading, isAdmin: true, isPlatform: false, tenantId: null };
    }
    const own = (identity.data.tenant_id ?? "").trim().toLowerCase();
    const platform = identity.data.is_platform_admin === true;
    const admin = platform || identity.data.is_tenant_admin === true;
    return { loaded: true, isAdmin: admin, isPlatform: platform, tenantId: own || null };
  }, [identity.data, identity.isLoading]);
}

/** The actor, the organization in the header's scope, and the one a deploy action targets. */
export function useDeployTarget(scope: Scope): { actor: Actor; scopeTenant: string | null; targetTenant: string | null } {
  const actor = useActor();
  const scopeTenant = scope.tenantId ? scope.tenantId.trim().toLowerCase() : null;
  const targetTenant = scopeTenant ?? (actor.isPlatform ? null : actor.tenantId);
  return { actor, scopeTenant, targetTenant };
}
