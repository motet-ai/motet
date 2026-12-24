/**
 * Motet - Ops Dashboard - Providers API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Typed fetch helpers for an organization's model provider keys over
 *     /api/v1/providers:
 *     - GET    /api/v1/providers?tenant_id=                    per provider: whose key, own key, policy
 *     - GET    /api/v1/providers/summary                       one line per tenant (platform admins)
 *     - PUT    /api/v1/providers/{provider}/key?tenant_id=     set or replace (checked with the provider first)
 *     - POST   /api/v1/providers/{provider}/test?tenant_id=    check the stored key again
 *     - DELETE /api/v1/providers/{provider}/key?tenant_id=     remove
 *     - GET    /api/v1/providers/policy?tenant_id=             default, override, effective policy
 *     - PUT    /api/v1/providers/policy                        the platform default (platform admins)
 *     - PUT    /api/v1/tenants/{id}/provider-policy            an override (own_keys_only alone for a tenant admin)
 *     - DELETE /api/v1/tenants/{id}/provider-policy            inherit the default again (platform admins)
 *
 *     A key goes up once and never comes back: the status gives its last
 *     four characters, endpoint, and when it was set and tested.
 *
 * Notes:
 *     Errors are ``DeployApiError`` with the API's status and ``detail``.
 */
import { request, withTenant } from "./deploy";

export interface ModelPrice {
  input_per_mtok: number;
  output_per_mtok: number;
  cache_read_per_mtok?: number | null;
}

export interface OwnKey {
  last_four: string;
  base_url: string | null;
  organization: string | null;
  project: string | null;
  set_at: string | null;
  set_by: string | null;
  tested_at: string | null;
  models: Record<string, ModelPrice>;
  unpriced_models: string[];
}

export interface Allowance {
  usd: number;
  period: "once" | "month";
  on_exhausted: "refuse" | "warn" | "bill_overage";
}

export interface ProviderTerms {
  platform_fallback?: boolean | null;
}

export interface PolicyDocument {
  default?: ProviderTerms;
  providers?: Record<string, ProviderTerms>;
  allowance?: Allowance | null;
  markup_pct?: number | null;
  own_keys_only?: string[];
  own_endpoints?: boolean | null;
}

export interface EffectivePolicy {
  fallback: Record<string, boolean>;
  platform_fallback: Record<string, boolean>;
  allowance: Allowance | null;
  markup_pct: number;
  own_keys_only: string[];
}

export interface PolicyResponse {
  tenant_id: string | null;
  default: PolicyDocument;
  override: PolicyDocument | null;
  effective: EffectivePolicy;
  allowance_used_usd: number;
}

export interface ProviderStatus {
  provider: string;
  label: string;
  key_source: "tenant" | "principal" | "platform" | null;
  refusal: string | null;
  own_key: OwnKey | null;
  platform_fallback: boolean;
  platform_allowed: boolean;
  own_key_only: boolean;
  endpoint_allowed: boolean;
}

export interface ProvidersResponse {
  tenant_id: string;
  providers: ProviderStatus[];
  allowance: Allowance | null;
  allowance_used_usd: number;
  markup_pct: number;
  policy_editable: boolean;
}

export interface KeyCheckResponse {
  ok: boolean;
  message: string;
  status: ProviderStatus | null;
}

export interface SetKeyBody {
  api_key: string;
  base_url?: string | null;
  organization?: string | null;
  project?: string | null;
  models?: Record<string, ModelPrice>;
}

export interface TenantProviderSummary {
  tenant_id: string;
  own_keys: string[];
  platform: string[];
  summary: string;
}

const keyPath = (provider: string, suffix: string): string =>
  `/api/v1/providers/${encodeURIComponent(provider)}/${suffix}`;

export function fetchProviders(tenantId: string | null): Promise<ProvidersResponse> {
  return request<ProvidersResponse>(withTenant("/api/v1/providers", tenantId));
}

export function fetchProviderSummary(): Promise<{ tenants: TenantProviderSummary[] }> {
  return request<{ tenants: TenantProviderSummary[] }>("/api/v1/providers/summary");
}

export function setProviderKey(provider: string, tenantId: string | null, body: SetKeyBody): Promise<KeyCheckResponse> {
  return request<KeyCheckResponse>(withTenant(keyPath(provider, "key"), tenantId), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function testProviderKey(provider: string, tenantId: string | null): Promise<KeyCheckResponse> {
  return request<KeyCheckResponse>(withTenant(keyPath(provider, "test"), tenantId), { method: "POST" });
}

export function removeProviderKey(provider: string, tenantId: string | null): Promise<ProviderStatus> {
  return request<ProviderStatus>(withTenant(keyPath(provider, "key"), tenantId), { method: "DELETE" });
}

export function fetchPolicy(tenantId: string | null): Promise<PolicyResponse> {
  return request<PolicyResponse>(withTenant("/api/v1/providers/policy", tenantId));
}

export function setDefaultPolicy(body: PolicyDocument): Promise<PolicyResponse> {
  return request<PolicyResponse>("/api/v1/providers/policy", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

const tenantPolicyPath = (tenantId: string): string =>
  `/api/v1/tenants/${encodeURIComponent(tenantId)}/provider-policy`;

export function setTenantPolicy(tenantId: string, body: PolicyDocument): Promise<PolicyResponse> {
  return request<PolicyResponse>(tenantPolicyPath(tenantId), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function clearTenantPolicy(tenantId: string): Promise<PolicyResponse> {
  return request<PolicyResponse>(tenantPolicyPath(tenantId), { method: "DELETE" });
}

export const providersQueryKey = (tenantId: string | null) => ["providers", tenantId] as const;
