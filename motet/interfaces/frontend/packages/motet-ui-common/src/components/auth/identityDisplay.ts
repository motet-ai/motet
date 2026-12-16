/**
 * Motet - Motet UI Common - Identity Display
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Label helpers for the signed-in user control. Organization display
 *     name wins; tenant id is the fallback when two logins share a name.
 *
 * Dependencies:
 *     None
 *
 * Usage:
 *     formatSignedInAs("Acme User", "Demo Org", "demo-org")
 *     // "Signed in as Acme User · Demo Org"
 */

export function organizationLabel(
  organizationName?: string | null,
  tenantId?: string | null,
): string {
  return String(organizationName || tenantId || "").trim();
}

export function formatUserIdentity(
  displayName?: string | null,
  organizationName?: string | null,
  tenantId?: string | null,
): { name: string; organization: string } {
  const name = String(displayName || "User").trim() || "User";
  return { name, organization: organizationLabel(organizationName, tenantId) };
}

export function formatSignedInAs(
  displayName?: string | null,
  organizationName?: string | null,
  tenantId?: string | null,
): string {
  const { name, organization } = formatUserIdentity(displayName, organizationName, tenantId);
  return organization ? `Signed in as ${name} · ${organization}` : `Signed in as ${name}`;
}
