/**
 * Motet - Ops Dashboard - Tool policy and approvals API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Calls for the organization's tool policy (``/api/v1/tool-policy``:
 *     its rules, add and remove; whether agents may use the provider's own
 *     tools) and approvals (``/api/v1/approvals``: the
 *     queue, open a request (an approver's read is recorded), approve with
 *     optional edits, reject, the metrics, and approvers: list, assign,
 *     remove), and the caller's own approver and reviewer grants
 *     (``/api/v1/identity/grants``, which open Manage to them). A refusal (403, 404, 409 already decided, 422) is raised as
 *     an ``HttpError`` carrying the API's message.
 *
 *     The shapes and the pure rules are in ``oversightRules.ts``,
 *     re-exported here.
 *
 * Usage:
 *     const { rules } = await fetchToolRules(scope);
 *     await approveRequest(id, { edits: {}, note: "" });
 *
 * Notes:
 *     - Rules and approvers take the Manage scope's organization (a
 *       platform admin names one); approvals are always the caller's own.
 */
import { getAuthHeaders, readHttpError } from "./http";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type {
  ApprovalDetail,
  ApprovalList,
  ApprovalMetrics,
  ApprovalView,
  Approver,
  ApproverList,
  ProviderToolMode,
  ProviderToolSetting,
  ProviderToolSettings,
  ToolRule,
  ToolRuleCreate,
  ToolRuleList,
} from "./oversightRules";

export * from "./oversightRules";

const POLICY = "/api/v1/tool-policy";
const APPROVALS = "/api/v1/approvals";

async function call<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

/** The caller's own open approver and reviewer grants (``kind`` is "approver" or "reviewer"). */
export async function fetchOwnGrants(): Promise<{ kind: string }[]> {
  return (await call<{ grants?: { kind: string }[] }>("/api/v1/identity/grants")).grants ?? [];
}

export function fetchToolRules(scope: Scope): Promise<ToolRuleList> {
  return call(scopedUrl(`${POLICY}/rules`, organizationScope(scope)));
}

export function addToolRule(scope: Scope, body: ToolRuleCreate): Promise<ToolRule> {
  return call(scopedUrl(`${POLICY}/rules`, organizationScope(scope)), "POST", body);
}

export function removeToolRule(scope: Scope, ruleId: string): Promise<ToolRule> {
  return call(scopedUrl(`${POLICY}/rules/${encodeURIComponent(ruleId)}`, organizationScope(scope)), "DELETE");
}

export function fetchProviderTools(scope: Scope): Promise<ProviderToolSettings> {
  return call(scopedUrl(`${POLICY}/provider-tools`, organizationScope(scope)));
}

export function setProviderTools(
  scope: Scope,
  body: { mode: ProviderToolMode; project_id?: string | null; agent_id?: string | null },
): Promise<ProviderToolSetting> {
  return call(scopedUrl(`${POLICY}/provider-tools`, organizationScope(scope)), "PUT", body);
}

export function removeProviderToolSetting(scope: Scope, settingId: string): Promise<ProviderToolSetting> {
  return call(scopedUrl(`${POLICY}/provider-tools/${encodeURIComponent(settingId)}`, organizationScope(scope)), "DELETE");
}

export function fetchApprovers(scope: Scope): Promise<ApproverList> {
  return call(scopedUrl(`${APPROVALS}/approvers`, organizationScope(scope)));
}

export function assignApprover(
  scope: Scope,
  body: { principal_id: string; project_id?: string | null; agent_id?: string | null },
): Promise<Approver> {
  return call(scopedUrl(`${APPROVALS}/approvers`, organizationScope(scope)), "POST", body);
}

export function removeApprover(scope: Scope, grantId: string): Promise<Approver> {
  return call(scopedUrl(`${APPROVALS}/approvers/${encodeURIComponent(grantId)}`, organizationScope(scope)), "DELETE");
}

/** The requests the caller decides (an admin: all of the organization's), pending first. */
export function fetchApprovals(status?: string | null): Promise<ApprovalList> {
  return call(status ? `${APPROVALS}?status=${encodeURIComponent(status)}` : APPROVALS);
}

/** Open a request with its calls; an approver's read is recorded. */
export function openApproval(approvalId: string): Promise<ApprovalDetail> {
  return call(`${APPROVALS}/${encodeURIComponent(approvalId)}`);
}

export function approveRequest(
  approvalId: string,
  body: { edits: Record<string, Record<string, unknown>>; note: string },
): Promise<ApprovalView> {
  return call(`${APPROVALS}/${encodeURIComponent(approvalId)}/approve`, "POST", body);
}

export function rejectRequest(approvalId: string, note: string): Promise<ApprovalView> {
  return call(`${APPROVALS}/${encodeURIComponent(approvalId)}/reject`, "POST", { note });
}

export function fetchApprovalMetrics(days = 30): Promise<ApprovalMetrics> {
  return call(`${APPROVALS}/metrics?days=${days}`);
}
