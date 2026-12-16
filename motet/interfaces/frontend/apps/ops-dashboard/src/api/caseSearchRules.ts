/**
 * Motet - Ops Dashboard - Search inside a case
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The shapes and pure helpers behind the Search dialog on Manage ›
 *     Cases (POST /api/v1/cases/{id}/search): the holder of an open case
 *     searches the content of the covered people's files or conversations.
 *     The API records the query for each person searched before it
 *     searches, and answers with which files matched (name, owner, pages)
 *     or which conversations (owner, the days), never a snippet, a passage
 *     or a title.
 *
 *     - ``canSearchCase``: only the holder, while the case is open and the
 *       organization's setting is not off.
 *     - ``caseSearchProblem`` / ``caseSearchBody``: the query's checks and
 *       the request body.
 *     - ``caseSearchScope``: the scope a result opens in (a project case's
 *       own project, else the page's).
 *     - ``caseSearchRows``: the files or conversations as one list of rows
 *       for the dialog, best match first, with the pages or days in words.
 *     - ``caseSearchSummary``: what was found and how many people were
 *       searched, in words.
 *
 *     No network here, so ``caseSearchRules.test.ts`` runs under plain
 *     Node; the call is ``searchCase`` in ``cases.ts``, which re-exports
 *     this module.
 *
 * Usage:
 *     if (!caseSearchProblem(query)) rows = caseSearchRows(await searchCase(scope, c.case_id, caseSearchBody(query, kind)));
 *
 * Notes:
 *     - Opening a result is an ordinary open (files ``/open``,
 *       conversations ``/admin-open``) that the case covers, so no reason
 *       is asked; each open writes its own access row.
 */
import type { Scope } from "../hooks/useScope";
import { parseAdminDataAccess, type CaseView } from "./adminAccessRules";
import type { PrincipalLabels } from "./principals";

export type CaseSearchKind = "files" | "conversations";

export const CASE_SEARCH_KINDS: { value: CaseSearchKind; label: string }[] = [
  { value: "files", label: "Files" },
  { value: "conversations", label: "Conversations" },
];

export const CASE_SEARCH_QUERY_MAX = 1000;

export interface CaseSearchRequest {
  query: string;
  kind: CaseSearchKind;
}

export interface CaseFileHit {
  artifact_id: string;
  file: string;
  owner_id: string;
  pages: number[];
  score: number;
}

export interface CaseConversationHit {
  conversation_id: string;
  owner_id: string;
  /** YYYY-MM-DD, the days the matching passages were said. */
  dates: string[];
  score: number;
}

export interface CaseSearchResponse {
  case_id: string;
  kind: CaseSearchKind | string;
  query: string;
  people_searched: string[];
  files: CaseFileHit[];
  conversations: CaseConversationHit[];
  truncated: boolean;
  principals: PrincipalLabels;
}

/** Whether the caller may search under the case: its holder, while it is open, with the setting not off. */
export function canSearchCase(c: Pick<CaseView, "open" | "yours">, setting?: string | null): boolean {
  return c.open && c.yours && parseAdminDataAccess(setting) !== "off";
}

/** The query with its spaces collapsed, as the API records it. */
function normalizedQuery(query: string): string {
  return query.split(/\s+/).filter(Boolean).join(" ");
}

/** Why the search cannot be sent yet, or null when it can. */
export function caseSearchProblem(query: string): string | null {
  const q = normalizedQuery(query);
  if (!q) return "Type what to search for";
  if (q.length > CASE_SEARCH_QUERY_MAX) return `At most ${CASE_SEARCH_QUERY_MAX} characters`;
  return null;
}

export function caseSearchBody(query: string, kind: CaseSearchKind): CaseSearchRequest {
  return { query: normalizedQuery(query), kind };
}

/** The scope a result opens in: a project case's own project, else the page's. */
export function caseSearchScope(c: Pick<CaseView, "project_id">, scope: Scope): Scope {
  return { tenantId: scope.tenantId, projectId: c.project_id || scope.projectId };
}

export interface CaseSearchRow {
  key: string;
  kind: CaseSearchKind;
  /** The artifact id of a file, the id of a conversation. */
  id: string;
  ownerId: string;
  /** A file's name; empty for a conversation (its title is not shown until it is opened). */
  name: string;
  /** The pages that matched (files) or the days (conversations, YYYY-MM-DD, newest first). */
  pages: number[];
  dates: string[];
  score: number;
}

/** The results as rows, best match first. */
export function caseSearchRows(response: Pick<CaseSearchResponse, "files" | "conversations">): CaseSearchRow[] {
  const files: CaseSearchRow[] = (response.files ?? []).map((f) => ({
    key: `file:${f.artifact_id}`,
    kind: "files",
    id: f.artifact_id,
    ownerId: f.owner_id,
    name: f.file,
    pages: [...(f.pages ?? [])].sort((a, b) => a - b),
    dates: [],
    score: f.score,
  }));
  const conversations: CaseSearchRow[] = (response.conversations ?? []).map((c) => ({
    key: `conversation:${c.conversation_id}`,
    kind: "conversations",
    id: c.conversation_id,
    ownerId: c.owner_id,
    name: "",
    pages: [],
    dates: [...new Set(c.dates ?? [])].sort().reverse(),
    score: c.score,
  }));
  return [...files, ...conversations].sort((a, b) => b.score - a.score);
}

/** A file's matching pages in words: "", "Page 3", "Pages 1, 3 and 7", "Pages 1, 2, 3, 4, 5, 6 and 4 more". */
export function pagesText(pages: number[], shown = 6): string {
  if (!pages.length) return "";
  if (pages.length === 1) return `Page ${pages[0]}`;
  if (pages.length > shown) return `Pages ${pages.slice(0, shown).join(", ")} and ${pages.length - shown} more`;
  return `Pages ${pages.slice(0, -1).join(", ")} and ${pages[pages.length - 1]}`;
}

/** What was found, in words: "3 files matched, from 2 of 4 people searched." */
export function caseSearchSummary(response: Pick<CaseSearchResponse, "kind" | "files" | "conversations" | "people_searched">): string {
  const files = response.kind === "files";
  const hits: { owner_id: string }[] = files ? response.files ?? [] : response.conversations ?? [];
  const searched = response.people_searched?.length ?? 0;
  const people = `${searched} ${searched === 1 ? "person" : "people"} searched`;
  if (!hits.length) return `Nothing matched in the ${people}.`;
  const noun = files ? (hits.length === 1 ? "file" : "files") : hits.length === 1 ? "conversation" : "conversations";
  const owners = new Set(hits.map((h) => h.owner_id)).size;
  return `${hits.length} ${noun} matched, from ${owners} of ${people}.`;
}
