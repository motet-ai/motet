/**
 * Motet - Ops Dashboard - Memory fact rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The shapes the memory fact API returns and the pure helpers Manage ›
 *     Memory and Audit use with them: kind and source labels, count tags,
 *     the project's totals, the Audit link to an admin's memory actions on
 *     a person's facts (the access view filtered to that person), the
 *     export file name, and for project facts: who wrote one (an
 *     admin or a bundle), its group (waiting for review, current,
 *     replaced), the bundles that wrote them and the Audit link to a
 *     bundle's project-fact rows (task id ``bundle:<name>``). No network here, so
 *     ``memoryFactRules.test.ts`` runs under plain Node; the calls are in
 *     ``memoryFacts.ts``, which re-exports this module.
 *
 * Usage:
 *     import { kindLabel, memoryAuditPath } from "../api/memoryFacts";
 *     navigate(memoryAuditPath(scope, personId, MEMORY_VIEW_ACTION));
 */
import { scopedPath } from "./scope";
import type { PrincipalLabels } from "./principals";
import type { Scope } from "../hooks/useScope";

export const FACT_KINDS = ["preference", "profile", "instruction", "plan", "event", "knowledge"] as const;
export type FactKind = (typeof FACT_KINDS)[number];

export const FACT_SOURCES = ["user_stated", "user_confirmed", "admin", "bundle", "tool_result", "inferred"] as const;
export type FactSource = (typeof FACT_SOURCES)[number];

export const MEMORY_VIEW_ACTION = "api.memory_view";
export const MEMORY_EXPORT_ACTION = "api.memory_export";
export const MEMORY_FORGET_ACTION = "api.memory_forget";
export const MEMORY_AUDIT_ACTIONS = [MEMORY_VIEW_ACTION, MEMORY_EXPORT_ACTION, MEMORY_FORGET_ACTION] as const;
export type MemoryAuditAction = (typeof MEMORY_AUDIT_ACTIONS)[number];

export const PROJECT_FACT_WRITTEN_ACTION = "memory.project_fact_written";
export const PROJECT_FACT_APPROVED_ACTION = "memory.project_fact_approved";
export const PROJECT_FACT_REJECTED_ACTION = "memory.project_fact_rejected";
export const PROJECT_FACTS_FORGOTTEN_ACTION = "memory.project_facts_forgotten";

/** The reason the API accepts on a View or export (FactViewRequest.reason). */
export const REASON_MIN = 5;
export const REASON_MAX = 500;
/** The longest project fact the API accepts (FactCreateRequest.text). */
export const FACT_TEXT_MAX = 2000;

export interface FactGroupSummary {
  total: number;
  current: number;
  /** Held for the person's review: it contradicts a current fact. */
  held: number;
  superseded: number;
  kinds: Record<string, number>;
  sources: Record<string, number>;
  first_at?: string | null;
  last_at?: string | null;
}

export interface PersonFactSummary extends FactGroupSummary {
  principal_id: string;
}

export interface FactSummary {
  tenant_id: string;
  project_id: string;
  people: PersonFactSummary[];
  project: FactGroupSummary;
  principals: PrincipalLabels;
  truncated: boolean;
}

export interface FactEvidence {
  conversation_id?: string | null;
  turn_id?: string | null;
}

/** A fact without its text: what an admin sees before a View. */
export interface FactMeta {
  id: string;
  principal_id?: string | null;
  scope: string;
  kind: FactKind;
  source: FactSource;
  status: "current" | "held" | "superseded";
  /** A bundle's project fact waiting for an admin to approve or reject it. */
  review?: boolean;
  /** The bundle that wrote a project fact (source ``bundle``). */
  bundle_id?: string | null;
  conflicts_with?: string[];
  pinned: boolean;
  confidence: number;
  sensitivity: string;
  created_at: string;
  valid_from: string;
  valid_to?: string | null;
  updated_at?: string | null;
  superseded_by?: string | null;
  supersedes: string[];
  created_by: string;
  evidence?: FactEvidence | null;
}

export interface Fact extends FactMeta {
  text: string;
  subject?: string | null;
  entities: string[];
}

export interface FactMetaList {
  facts: FactMeta[];
  count: number;
  tenant_id: string;
  project_id: string;
  principal_id: string;
}

export interface FactList {
  facts: Fact[];
  count: number;
  tenant_id: string;
  project_id: string;
  principal_id?: string | null;
}

export interface FactExport {
  tenant_id: string;
  project_id: string;
  principal_id: string;
  exported_at: string;
  facts: Fact[];
}

export interface AdminForgetResult {
  deleted: number;
  ids: string[];
  vector_deleted: number;
  cascaded: number;
}

export interface FactWriteResult {
  fact: Fact;
  superseded: { id: string; content?: string }[];
  duplicate_of?: string | null;
}

export interface FactForgetResult {
  deleted: number;
  ids: string[];
  vector_deleted: number;
  cascaded: { id: string; content?: string }[];
}

export interface NewProjectFact {
  text: string;
  kind: FactKind;
  subject?: string;
  pinned?: boolean;
}

// ---------------------------------------------------------------------------
// Labels and helpers
// ---------------------------------------------------------------------------

const KIND_LABELS: Record<FactKind, string> = {
  preference: "Preference",
  profile: "Profile",
  instruction: "Instruction",
  plan: "Plan",
  event: "Event",
  knowledge: "Knowledge",
};

const SOURCE_LABELS: Record<FactSource, string> = {
  user_stated: "Said by the person",
  user_confirmed: "Confirmed by the person",
  admin: "Written by an admin",
  bundle: "Written by a bundle",
  tool_result: "From a tool",
  inferred: "Inferred",
};

const SOURCE_SHORT: Record<FactSource, string> = {
  user_stated: "Stated",
  user_confirmed: "Confirmed",
  admin: "Admin",
  bundle: "Bundle",
  tool_result: "Tool",
  inferred: "Inferred",
};

/** What a person may see for a kind ("preference" → "Preference"); an unknown kind as sent. */
export function kindLabel(kind: string): string {
  return KIND_LABELS[kind as FactKind] ?? kind;
}

/** A source in a sentence ("Said by the person"); an unknown source as sent. */
export function sourceLabel(source: string): string {
  return SOURCE_LABELS[source as FactSource] ?? source;
}

/** A source in a tag ("Stated"); an unknown source as sent. */
export function sourceShort(source: string): string {
  return SOURCE_SHORT[source as FactSource] ?? source;
}

/** Count entries with a value, largest first, ties by the vocabulary's order. */
export function countEntries(counts: Record<string, number>, order: readonly string[]): [string, number][] {
  const rank = (key: string) => {
    const index = order.indexOf(key);
    return index === -1 ? order.length : index;
  };
  return Object.entries(counts)
    .filter(([, n]) => n > 0)
    .sort((a, b) => b[1] - a[1] || rank(a[0]) - rank(b[0]) || a[0].localeCompare(b[0]));
}

export interface ProjectTotals {
  people: number;
  total: number;
  current: number;
  superseded: number;
  projectFacts: number;
  lastAt: string | null;
}

/** The project's totals: people with facts, their facts, and the project's own facts. */
export function projectTotals(summary: Pick<FactSummary, "people" | "project">): ProjectTotals {
  let total = 0;
  let current = 0;
  let superseded = 0;
  let lastAt: string | null = summary.project.last_at ?? null;
  for (const person of summary.people) {
    total += person.total;
    current += person.current;
    superseded += person.superseded;
    if (person.last_at && (!lastAt || Date.parse(person.last_at) > Date.parse(lastAt))) lastAt = person.last_at;
  }
  return {
    people: summary.people.length,
    total,
    current,
    superseded,
    projectFacts: summary.project.current,
    lastAt,
  };
}

/** What the action did, in the words the Audit page and this page use. */
export function memoryActionLabel(action: string): string | null {
  switch (action) {
    case MEMORY_VIEW_ACTION:
      return "Viewed facts";
    case MEMORY_EXPORT_ACTION:
      return "Exported facts";
    case MEMORY_FORGET_ACTION:
      return "Forgot facts";
    case PROJECT_FACT_WRITTEN_ACTION:
      return "Bundle wrote a project fact";
    case PROJECT_FACT_APPROVED_ACTION:
      return "Approved a bundle's project fact";
    case PROJECT_FACT_REJECTED_ACTION:
      return "Rejected a bundle's project fact";
    case PROJECT_FACTS_FORGOTTEN_ACTION:
      return "Forgot a bundle's project facts";
    default:
      return null;
  }
}

/** The bundle an Audit row of a project-fact action is about (its task id is ``bundle:<name>``). */
export function projectFactAuditBundle(taskId?: string | null): string | null {
  if (!taskId || !taskId.startsWith("bundle:")) return null;
  return taskId.slice("bundle:".length) || null;
}

/** The Audit page filtered to one bundle's project-fact rows. */
export function bundleFactsAuditPath(scope: Scope, bundleId: string, tenantId?: string | null): string {
  const linked: Scope = { ...scope, tenantId: scope.tenantId || tenantId || null };
  return scopedPath("/activity/audit", linked, { taskId: `bundle:${bundleId}` });
}

/** A project fact as Manage groups it: waiting for review, in use, or replaced. */
export type ProjectFactGroup = "review" | "current" | "superseded";

export function projectFactGroup(fact: Pick<FactMeta, "status">): ProjectFactGroup {
  if (fact.status === "held") return "review";
  return fact.status === "current" ? "current" : "superseded";
}

/** Who wrote a project fact, in words: "Admin" or "Bundle acme-crm". */
export function projectFactWriter(fact: Pick<FactMeta, "source" | "bundle_id">): string {
  return fact.source === "bundle" && fact.bundle_id ? `Bundle ${fact.bundle_id}` : "Admin";
}

/** The bundles that wrote any of ``facts``, sorted. */
export function factBundles(facts: Pick<FactMeta, "bundle_id">[]): string[] {
  return [...new Set(facts.map((f) => f.bundle_id).filter((b): b is string => Boolean(b)))].sort();
}

/**
 * The Audit page's "Access to people's data" view filtered to one person, or to one kind of action on their data.
 *
 * ``tenantId`` is the organization the facts belong to (from the API's
 * answer): a tenant admin's page may have no organization in its URL, and
 * the Audit page needs one to show the row.
 */
export function memoryAuditPath(scope: Scope, personId: string, action?: MemoryAuditAction,
                                tenantId?: string | null): string {
  const linked: Scope = { ...scope, tenantId: scope.tenantId || tenantId || null };
  return scopedPath("/activity/audit", linked, { view: "access", subjectId: personId, commandType: action });
}

/** A file name for a person's export: ``memory-<tenant>-<project>-<person>-<YYYY-MM-DD>.json``. */
export function exportFileName(exported: Pick<FactExport, "tenant_id" | "project_id" | "principal_id" | "exported_at">): string {
  const safe = (value: string) => value.replace(/[^A-Za-z0-9._-]+/g, "_").slice(0, 64) || "unknown";
  const day = (exported.exported_at || "").slice(0, 10) || "export";
  return `memory-${safe(exported.tenant_id)}-${safe(exported.project_id)}-${safe(exported.principal_id)}-${safe(day)}.json`;
}
