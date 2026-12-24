/**
 * Motet - Ops Dashboard - Model Endpoints API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Typed fetch helpers for an organization's model endpoints over
 *     /api/v1/model-endpoints:
 *     - GET    /api/v1/model-endpoints?tenant_id=           its own and the platform's
 *     - PUT    /api/v1/model-endpoints/{name}?tenant_id=    add or change one
 *     - DELETE /api/v1/model-endpoints/{name}?tenant_id=    remove one
 *
 *     A sign-in goes up and never comes back: a list gives the API key's last
 *     four characters, the username and the secret headers' names.
 *
 * Notes:
 *     Errors are ``DeployApiError`` with the API's status and ``detail``.
 */
import { request, withTenant } from "./deploy";
import type { EndpointProtocol, EndpointSignIn, EndpointModel } from "./modelEndpointRules";

export interface SignInSummary {
  api_key_last_four: string | null;
  username: string | null;
  header_names: string[];
}

export interface OwnEndpoint {
  name: string;
  base_url: string;
  protocol: EndpointProtocol;
  sign_in: SignInSummary;
  models: EndpointModel[];
  not_used_reason: string | null;
}

export interface ModelEndpointsResponse {
  tenant_id: string;
  own_endpoints_allowed: boolean;
  endpoints: OwnEndpoint[];
  platform_endpoints: { name: string; models: EndpointModel[] }[];
}

export interface SaveEndpointBody {
  base_url: string;
  protocol: EndpointProtocol;
  /** Left out: the stored sign-in is kept. */
  sign_in?: EndpointSignIn;
  models: EndpointModel[];
}

const path = (name: string): string => `/api/v1/model-endpoints/${encodeURIComponent(name)}`;

export function fetchModelEndpoints(tenantId: string | null): Promise<ModelEndpointsResponse> {
  return request<ModelEndpointsResponse>(withTenant("/api/v1/model-endpoints", tenantId));
}

export function saveModelEndpoint(name: string, tenantId: string | null, body: SaveEndpointBody): Promise<ModelEndpointsResponse> {
  return request<ModelEndpointsResponse>(withTenant(path(name), tenantId), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function removeModelEndpoint(name: string, tenantId: string | null): Promise<ModelEndpointsResponse> {
  return request<ModelEndpointsResponse>(withTenant(path(name), tenantId), { method: "DELETE" });
}

export const modelEndpointsQueryKey = (tenantId: string | null) => ["model-endpoints", tenantId] as const;
