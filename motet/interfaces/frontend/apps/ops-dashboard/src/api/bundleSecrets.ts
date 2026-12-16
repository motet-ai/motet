/**
 * Motet - Ops Dashboard - Bundle Secrets API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-08
 *
 * Description:
 *     Typed fetch helpers for a bundle's secrets and credential space in one
 *     tenant, over /api/v1/bundles:
 *     - GET    /api/v1/bundles/{bundle}/secrets?tenant_id=               each declared secret's status, needs_setup
 *     - PUT    /api/v1/bundles/{bundle}/secrets/{name}?tenant_id=        set or replace one ({value})
 *     - DELETE /api/v1/bundles/{bundle}/secrets/{name}?tenant_id=        clear one
 *     - DELETE /api/v1/bundles/{bundle}/credentials/{id}?tenant_id=      remove one row of the bundle's space
 *
 *     A value goes up once and never comes back: a status says set or not,
 *     when, by whom, and the last four characters.
 *
 * Notes:
 *     Errors are ``DeployApiError`` with the API's status and ``detail``.
 */
import { request, withTenant } from "./deploy";

export interface SecretStatus {
  name: string;
  description: string;
  required: boolean;
  set: boolean;
  set_at: string | null;
  set_by: string | null;
  last_four: string | null;
}

export interface BundleSecretsResponse {
  bundle_id: string;
  tenant_id: string;
  needs_setup: boolean;
  missing: string[];
  secrets: SecretStatus[];
}

export interface RemovedResponse {
  removed: boolean;
  bundle_id: string;
  tenant_id: string;
  credential_id: string;
}

const secretsPath = (bundleId: string, name = ""): string =>
  `/api/v1/bundles/${encodeURIComponent(bundleId)}/secrets${name ? `/${encodeURIComponent(name)}` : ""}`;

export function fetchBundleSecrets(bundleId: string, tenantId: string | null): Promise<BundleSecretsResponse> {
  return request<BundleSecretsResponse>(withTenant(secretsPath(bundleId), tenantId));
}

export function setBundleSecret(bundleId: string, tenantId: string | null, name: string, value: string): Promise<BundleSecretsResponse> {
  return request<BundleSecretsResponse>(withTenant(secretsPath(bundleId, name), tenantId), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ value }),
  });
}

export function clearBundleSecret(bundleId: string, tenantId: string | null, name: string): Promise<BundleSecretsResponse> {
  return request<BundleSecretsResponse>(withTenant(secretsPath(bundleId, name), tenantId), { method: "DELETE" });
}

export function removeBundleCredential(bundleId: string, tenantId: string | null, credentialId: string): Promise<RemovedResponse> {
  const path = `/api/v1/bundles/${encodeURIComponent(bundleId)}/credentials/${encodeURIComponent(credentialId)}`;
  return request<RemovedResponse>(withTenant(path, tenantId), { method: "DELETE" });
}

export const bundleSecretsQueryKey = (bundleId: string, tenantId: string | null) =>
  ["bundle-secrets", bundleId, tenantId] as const;
