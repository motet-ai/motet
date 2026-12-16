/**
 * Motet - Ops Dashboard - History Size Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     The Budgets tab's conversation history card, kept apart from React so
 *     it is unit-tested: the organization's history default and ceiling
 *     (``history_tokens`` and ``history_tokens_max`` at the top of its
 *     memory policy) and the same two values a project, an agent or an
 *     agent in one project sets for itself (``projects[id]``, ``agents[id]``,
 *     ``projects[id].agents[id]``), as the form shows them; what the admin
 *     typed checked; and the policy document PUT /api/v1/memories/policy
 *     takes. That PUT replaces the whole policy, so the update keeps every
 *     other field of every entry as stored. An empty field removes the
 *     setting (the default is then the platform's, and no ceiling applies);
 *     a row taken out of the form removes that entry's history fields.
 *
 * Dependencies:
 *     - none (plain TypeScript)
 *
 * Usage:
 *     const form = historySizeForm(policy);           // { tokens: "60000", ceiling: "", rows: [...] }
 *     const problem = historySizeProblem(form);       // null when it can be saved
 *     const body = historySizeUpdate(policy, form);   // the whole policy, history fields replaced
 */

export const HISTORY_TOKENS_MIN = 2_000;
export const HISTORY_TOKENS_MAX = 2_000_000;

interface HistoryFields {
  history_tokens?: number | null;
  history_tokens_max?: number | null;
}

type PolicyEntry = HistoryFields & Record<string, unknown>;
type ProjectEntry = PolicyEntry & { agents?: Record<string, PolicyEntry> };

/** The memory policy as GET /api/v1/memories/policy returns it; only the history fields are typed. */
export interface MemoryPolicyDocument {
  history_tokens?: number | null;
  history_tokens_max?: number | null;
  projects?: Record<string, ProjectEntry>;
  agents?: Record<string, PolicyEntry>;
  [field: string]: unknown;
}

export interface MemoryPolicyResponse {
  tenant_id: string;
  policy: MemoryPolicyDocument;
  effective: HistoryFields & Record<string, unknown>;
}

/** One project's, agent's or project's agent's own history size; ``project`` or ``agent`` empty means any. */
export interface HistoryOverrideRow {
  project: string;
  agent: string;
  tokens: string;
  ceiling: string;
}

export interface HistorySizeForm {
  tokens: string;
  ceiling: string;
  rows: HistoryOverrideRow[];
}

function shown(value: number | null | undefined): string {
  return typeof value === "number" && value > 0 ? String(value) : "";
}

function sets(entry: HistoryFields | undefined): boolean {
  return Boolean(entry && (entry.history_tokens || entry.history_tokens_max));
}

function row(project: string, agent: string, entry: HistoryFields): HistoryOverrideRow {
  return { project, agent, tokens: shown(entry.history_tokens), ceiling: shown(entry.history_tokens_max) };
}

/** The form for a stored policy: the organization's two values, then every entry that sets its own. */
export function historySizeForm(policy: MemoryPolicyDocument | undefined): HistorySizeForm {
  const rows: HistoryOverrideRow[] = [];
  for (const [id, project] of Object.entries(policy?.projects ?? {})) {
    if (sets(project)) rows.push(row(id, "", project));
    for (const [agent, entry] of Object.entries(project.agents ?? {})) {
      if (sets(entry)) rows.push(row(id, agent, entry));
    }
  }
  for (const [agent, entry] of Object.entries(policy?.agents ?? {})) {
    if (sets(entry)) rows.push(row("", agent, entry));
  }
  return { tokens: shown(policy?.history_tokens), ceiling: shown(policy?.history_tokens_max), rows };
}

function parsed(text: string): number | null | "bad" {
  const trimmed = text.replace(/[,\s_]/g, "");
  if (!trimmed) return null;
  if (!/^\d+$/.test(trimmed)) return "bad";
  return Number(trimmed);
}

/** How a row is named in a message: "project staging", "agent acme.research in project staging". */
export function overrideLabel(entry: { project: string; agent: string }): string {
  const project = entry.project.trim();
  const agent = entry.agent.trim();
  if (project && agent) return `agent ${agent} in project ${project}`;
  return agent ? `agent ${agent}` : `project ${project}`;
}

function sizeProblem(tokensText: string, ceilingText: string, who: string): string | null {
  const range = `${HISTORY_TOKENS_MIN.toLocaleString("en-US")} to ${HISTORY_TOKENS_MAX.toLocaleString("en-US")} tokens`;
  const tokens = parsed(tokensText);
  const ceiling = parsed(ceilingText);
  const of = who ? ` of ${who}` : "";
  if (tokens === "bad" || (tokens !== null && (tokens < HISTORY_TOKENS_MIN || tokens > HISTORY_TOKENS_MAX))) {
    return `History size${of} must be a whole number from ${range}, or empty`;
  }
  if (ceiling === "bad" || (ceiling !== null && (ceiling < HISTORY_TOKENS_MIN || ceiling > HISTORY_TOKENS_MAX))) {
    return `Ceiling${of} must be a whole number from ${range}, or empty`;
  }
  if (tokens !== null && ceiling !== null && tokens > ceiling) {
    return `History size${of} must not be above ${who ? "its" : "the"} ceiling`;
  }
  return null;
}

export function historySizeProblem(form: HistorySizeForm): string | null {
  const organization = sizeProblem(form.tokens, form.ceiling, "");
  if (organization) return organization;
  const seen = new Set<string>();
  for (const entry of form.rows) {
    const project = entry.project.trim();
    const agent = entry.agent.trim();
    if (!project && !agent) return "Choose a project, an agent or both for each row, or remove the row";
    const who = overrideLabel(entry);
    const key = `${project}\u0000${agent}`;
    if (seen.has(key)) return `There are two rows for ${who}`;
    seen.add(key);
    if (parsed(entry.tokens) === null && parsed(entry.ceiling) === null) {
      return `Give ${who} a history size or a ceiling, or remove the row`;
    }
    const problem = sizeProblem(entry.tokens, entry.ceiling, who);
    if (problem) return problem;
  }
  return null;
}

function setSizes(entry: PolicyEntry, tokensText: string, ceilingText: string): void {
  delete entry.history_tokens;
  delete entry.history_tokens_max;
  const tokens = parsed(tokensText);
  const ceiling = parsed(ceilingText);
  if (typeof tokens === "number") entry.history_tokens = tokens;
  if (typeof ceiling === "number") entry.history_tokens_max = ceiling;
}

/**
 * Whether an entry sets nothing: every field is unset, as the API returns it (``null``) or left out,
 * and every map in it (a project's ``agents`` and ``bundles``) is empty.
 */
function setsNothing(entry: object): boolean {
  return Object.values(entry).every(
    (value) => value == null || (typeof value === "object" && !Array.isArray(value) && !Object.keys(value).length),
  );
}

/**
 * The whole policy with every history field replaced by the form's: the organization's two values and
 * one entry per row. A field left empty, and an entry with no row, lose their history fields and keep
 * everything else; an entry left with nothing in it is taken out.
 */
export function historySizeUpdate(policy: MemoryPolicyDocument | undefined, form: HistorySizeForm): MemoryPolicyDocument {
  const body: MemoryPolicyDocument = structuredClone(policy ?? {});
  setSizes(body, form.tokens, form.ceiling);
  const projects: Record<string, ProjectEntry> = body.projects ?? {};
  const agents: Record<string, PolicyEntry> = body.agents ?? {};
  for (const project of Object.values(projects)) {
    setSizes(project, "", "");
    for (const entry of Object.values(project.agents ?? {})) setSizes(entry, "", "");
  }
  for (const entry of Object.values(agents)) setSizes(entry, "", "");

  for (const chosen of form.rows) {
    const projectId = chosen.project.trim();
    const agentId = chosen.agent.trim();
    if (!projectId && !agentId) continue;
    let target: PolicyEntry;
    if (projectId) {
      const project = (projects[projectId] ??= {});
      target = agentId ? ((project.agents ??= {})[agentId] ??= {}) : project;
    } else {
      target = agents[agentId] ??= {};
    }
    setSizes(target, chosen.tokens, chosen.ceiling);
  }

  for (const [id, project] of Object.entries(projects)) {
    for (const [agentId, entry] of Object.entries(project.agents ?? {})) {
      if (setsNothing(entry)) delete project.agents?.[agentId];
    }
    if (project.agents && !Object.keys(project.agents).length) delete project.agents;
    if (setsNothing(project)) delete projects[id];
  }
  for (const [agentId, entry] of Object.entries(agents)) {
    if (setsNothing(entry)) delete agents[agentId];
  }
  if (Object.keys(projects).length) body.projects = projects;
  else delete body.projects;
  if (Object.keys(agents).length) body.agents = agents;
  else delete body.agents;
  return body;
}
