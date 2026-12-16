/**
 * Motet - Ops Dashboard - Memory facts API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Calls and labels for Manage › Memory, the organization's view of what
 *     agents remember in a project (``/api/v1/memories/facts/...``, tenant
 *     admins). A person's facts come as counts (``fetchFactSummary``) and as
 *     rows without text (``fetchPersonFacts``). Reading their text
 *     (``viewPersonFacts``), exporting them (``exportPersonFacts``) and
 *     forgetting them (``forgetPersonFacts``) each write an Audit row first;
 *     they need an open case of the caller's that covers the person, or a
 *     reason (403 without either, and under the organization's ``off``
 *     setting, where ``fetchPersonFacts`` is refused too and the summary's
 *     counts are all an admin sees). When the row cannot be written the
 *     API answers 503 and nothing happens; these calls raise every
 *     failure as an ``HttpError``. Project facts
 *     (``fetchProjectFacts``, ``createProjectFact``, ``forgetProjectFact``)
 *     are written by admins, or by bundles with ``memory: project_write``,
 *     and carry their text; an admin approves or rejects a bundle's fact
 *     waiting for review (``approveProjectFact``, ``rejectProjectFact``) and
 *     forgets every fact of one bundle (``forgetBundleProjectFacts``), each
 *     an Audit row first.
 *
 *     Types, labels and the other pure helpers are in ``memoryFactRules.ts``
 *     and re-exported here.
 *
 * Usage:
 *     const summary = await fetchFactSummary(scope);
 *     const shown = await viewPersonFacts(scope, personId, { reason: "Ticket 4411: asked what is stored" });
 *     const insideCase = await exportPersonFacts(scope, personId, {});
 *     navigate(memoryAuditPath(scope, personId, MEMORY_VIEW_ACTION));
 *
 * Notes:
 *     - Nothing here caches fact text: View and export are plain calls, not
 *       React Query reads, so the text lives only in the component that
 *       asked for it.
 *     - The Audit row's ``task_id`` is ``principal:<person>`` and its
 *       command type the action, which is what ``memoryAuditPath`` filters on.
 */
import { getAuthHeaders, readHttpError } from "./http";
import { scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type {
  AdminForgetResult,
  FactExport,
  FactForgetResult,
  FactList,
  FactMetaList,
  FactSummary,
  FactWriteResult,
  NewProjectFact,
} from "./memoryFactRules";

export * from "./memoryFactRules";

const BASE = "/api/v1/memories/facts";

async function getJson<T>(url: string): Promise<T> {
  const response = await fetch(url, { headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

async function sendJson<T>(url: string, method: string, body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

function personUrl(personId: string, suffix = ""): string {
  return `${BASE}/people/${encodeURIComponent(personId)}${suffix}`;
}

export function fetchFactSummary(scope: Scope): Promise<FactSummary> {
  return getJson(scopedUrl(`${BASE}/summary`, scope));
}

export function fetchPersonFacts(scope: Scope, personId: string): Promise<FactMetaList> {
  return getJson(scopedUrl(personUrl(personId), scope));
}

/** Read a person's fact text: inside an open case of the caller's that covers them, or with ``reason``. */
export function viewPersonFacts(
  scope: Scope,
  personId: string,
  body: { reason?: string; fact_ids?: string[]; include_superseded?: boolean },
): Promise<FactList> {
  return sendJson(scopedUrl(personUrl(personId, "/view"), scope), "POST", body);
}

/** Export a person's facts: inside a covering case (no ``reason``) or with one. */
export function exportPersonFacts(scope: Scope, personId: string, body: { reason?: string }): Promise<FactExport> {
  return sendJson(scopedUrl(personUrl(personId, "/export"), scope), "POST", body);
}

export function forgetPersonFacts(
  scope: Scope,
  personId: string,
  body: { fact_ids?: string[]; all?: boolean; reason?: string },
): Promise<AdminForgetResult> {
  return sendJson(scopedUrl(personUrl(personId, "/forget"), scope), "POST", body);
}

export function fetchProjectFacts(scope: Scope, includeSuperseded: boolean): Promise<FactList> {
  return getJson(scopedUrl(`${BASE}/project`, scope, { include_superseded: includeSuperseded }));
}

export function createProjectFact(scope: Scope, fact: NewProjectFact): Promise<FactWriteResult> {
  return sendJson(scopedUrl(`${BASE}/project`, scope), "POST", fact);
}

export function forgetProjectFact(scope: Scope, factId: string): Promise<FactForgetResult> {
  return sendJson(scopedUrl(`${BASE}/project/${encodeURIComponent(factId)}`, scope), "DELETE");
}

export interface ProjectFactReview {
  id: string;
  status: "current" | "rejected";
  superseded: string[];
}

/** Approve a bundle's project fact waiting for review (an Audit row is written first). */
export function approveProjectFact(scope: Scope, factId: string): Promise<ProjectFactReview> {
  return sendJson(scopedUrl(`${BASE}/project/${encodeURIComponent(factId)}/approve`, scope), "POST", {});
}

/** Reject (delete) a bundle's project fact waiting for review (an Audit row is written first). */
export function rejectProjectFact(scope: Scope, factId: string): Promise<ProjectFactReview> {
  return sendJson(scopedUrl(`${BASE}/project/${encodeURIComponent(factId)}/reject`, scope), "POST", {});
}

/** Forget every project fact one bundle wrote in the project (an Audit row is written first). */
export function forgetBundleProjectFacts(scope: Scope, bundleId: string): Promise<AdminForgetResult> {
  return sendJson(scopedUrl(`${BASE}/project/forget-bundle`, scope), "POST", { bundle_id: bundleId });
}

/** Hand the browser a JSON file to save. */
export function downloadJson(fileName: string, value: unknown): void {
  const blob = new Blob([JSON.stringify(value, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = fileName;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
