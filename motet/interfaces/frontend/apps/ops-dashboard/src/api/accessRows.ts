/**
 * Motet - Ops Dashboard - Access rows
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     How Manage reads an access row of the audit record: a read of a
 *     person's content by someone else, with whose content
 *     (``subject_id``), on what basis (``access_basis``), under which grant
 *     (``grant_id``, a case's id) and which item (``item_ref``,
 *     ``kind:id``). A project share's row is file activity; the other bases
 *     are exceptions to privacy. Labels for the basis, the action (files,
 *     memories, conversations, a search inside a case, deleting all of a
 *     person's data) and the item's kind (file, memory, conversation,
 *     person), the Manage page an access row's person links to, and the
 *     rows of a case being opened, renewed or closed and of the
 *     organization's admin data access changing.
 *     Run: npx tsx --test src/api/accessRows.test.ts
 */
import type { Scope } from "../hooks/useScope";
import { memoryActionLabel } from "./memoryFactRules";
import { scopedPath } from "./scope";

export type AccessBasis = "project_share" | "case" | "reason" | "support_share" | "approval" | "review";

/** The bases that are exceptions to privacy: the "Access to people's data" view's basis filter. */
export const ACCESS_BASES: AccessBasis[] = ["case", "reason", "support_share", "approval", "review"];

export const FILE_VIEW_ACTION = "api.file_view";
export const FILE_DOWNLOAD_ACTION = "api.file_download";
export const FILE_DELETE_ACTION = "api.file_delete";
export const FILE_SEARCH_ACTION = "api.file_search";
export const CONVERSATION_VIEW_ACTION = "api.conversation_view";
export const CONVERSATION_EXPORT_ACTION = "api.conversation_export";
export const CONVERSATION_DELETE_ACTION = "api.conversation_delete";
export const CONVERSATION_SEARCH_ACTION = "api.conversation_search_admin";
export const PERSON_DATA_DELETED_ACTION = "api.person_data_deleted";
export const SUPPORT_READ_ACTION = "api.support_read";

const ACTION_LABELS: Record<string, string> = {
  [FILE_VIEW_ACTION]: "Opened a file",
  [FILE_DOWNLOAD_ACTION]: "Downloaded a file",
  [FILE_DELETE_ACTION]: "Deleted a file",
  [FILE_SEARCH_ACTION]: "Searched files",
  [CONVERSATION_VIEW_ACTION]: "Opened a conversation",
  [CONVERSATION_EXPORT_ACTION]: "Exported a conversation",
  [CONVERSATION_DELETE_ACTION]: "Deleted a conversation",
  [CONVERSATION_SEARCH_ACTION]: "Searched conversations",
  [PERSON_DATA_DELETED_ACTION]: "Deleted a person's data",
  [SUPPORT_READ_ACTION]: "Read a support request",
};

const ITEM_KIND_LABELS: Record<string, string> = {
  file: "file",
  memory: "memory",
  conversation: "conversation",
  person: "all their data",
};

/** The Audit rows of a case's life and of the organization's setting changing (not reads). */
export const CASE_OPENED_ACTION = "case.opened";
export const CASE_RENEWED_ACTION = "case.renewed";
export const CASE_CLOSED_ACTION = "case.closed";
export const ADMIN_DATA_ACCESS_SET_ACTION = "api.admin_data_access_set";

const BASIS_LABELS: Record<AccessBasis, string> = {
  project_share: "Project share",
  case: "Case",
  reason: "Reason",
  support_share: "Support share",
  approval: "Approval",
  review: "Review",
};

/** The basis in words ("Case", "Support share"); an unknown basis as written. */
export function accessBasisLabel(basis?: string | null): string {
  return (basis && BASIS_LABELS[basis as AccessBasis]) || basis || "";
}

/** What an access row's reader did, in words: "Opened a file", "Searched conversations", "Viewed facts". */
export function accessActionLabel(type?: string | null): string {
  if (!type) return "";
  return ACTION_LABELS[type] ?? memoryActionLabel(type) ?? type;
}

/** The action with its person, as the full record reads it: "Opened a conversation of", "Deleted the data of". */
export function accessActionOf(type?: string | null): string {
  if (type === PERSON_DATA_DELETED_ACTION) return "Deleted the data of";
  return `${accessActionLabel(type)} of`;
}

/** A case or setting row in words ("Opened a case"), or null for any other command type. */
export function privacyChangeLabel(type?: string | null): string | null {
  switch (type) {
    case CASE_OPENED_ACTION:
      return "Opened a case";
    case CASE_RENEWED_ACTION:
      return "Renewed a case";
    case CASE_CLOSED_ACTION:
      return "Closed a case";
    case ADMIN_DATA_ACCESS_SET_ACTION:
      return "Changed admin access to people's data";
    default:
      return null;
  }
}

/** The kind of item an access row read: "file", "memory", "conversation", "person", or null when it names none. */
export function accessItemKind(itemRef?: string | null): string | null {
  const kind = (itemRef || "").split(":", 1)[0];
  return kind || null;
}

/** The item's kind as its tag reads: "file", "conversation", "all their data" (a person); unknown as written. */
export function accessItemKindLabel(itemRef?: string | null): string | null {
  const kind = accessItemKind(itemRef);
  return kind ? ITEM_KIND_LABELS[kind] ?? kind : null;
}

/**
 * The Manage page an access row's person links to, with its label: their facts on Memory for a memory row,
 * their conversations on Conversations for a conversation row; null for any other row.
 */
export function accessSubjectLink(
  row: { subject_id?: string | null; item_ref?: string | null },
  scope: Scope,
): { label: string; to: string } | null {
  if (!row.subject_id) return null;
  const kind = accessItemKind(row.item_ref);
  if (kind === "memory") return { label: "memory", to: scopedPath("/data/memory", scope, { person: row.subject_id }) };
  if (kind === "conversation") {
    return { label: "conversations", to: scopedPath("/data/conversations", scope, { owner: row.subject_id }) };
  }
  return null;
}
