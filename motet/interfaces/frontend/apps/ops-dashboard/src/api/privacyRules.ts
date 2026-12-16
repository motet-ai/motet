/**
 * Motet - Ops Dashboard - Privacy page rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     The shapes and pure helpers behind Manage › Privacy:
 *
 *     - File sharing: what each project's ``file_sharing`` (members,
 *       admins, off) means, in words (``fileSharingLabel``), shared with
 *       Organization settings, where it is changed; ``workflow_sharing``
 *       the same for authored workflows (``workflowSharingLabel``).
 *     - Accounts for agents' code: what each project's ``agent_accounts``
 *       means, in words (``agentAccountsLabel``), shared the same way.
 *     - Retention (GET /api/v1/privacy/retention): one row per kind of
 *       record with its period in days (null: kept until deleted) and who
 *       sets it; ``retentionPeriod`` says how long in words. A row with
 *       ``min_days`` and ``max_days`` (the audit record) is the
 *       organization's admin's to change (``retentionEditable``,
 *       ``retentionDaysProblem``).
 *     - Deleting all of a person's data (POST
 *       /api/v1/privacy/people/{id}/delete-all): what is chosen in words
 *       (``deleteAllWhat``; ``audit`` replaces the person's id on the
 *       project's Audit rows with a one-way stand-in and deletes nothing),
 *       why the form cannot be sent yet
 *       (``deleteAllProblem``), the request body (``deleteAllBody``), the
 *       confirmation that names the person and the project and says it
 *       cannot be undone and is recorded (``deleteAllConfirmation``), the
 *       typed name that confirms it (``deleteAllConfirmed``), and what was
 *       deleted, in words (``deleteAllResult``).
 *
 *     No network here, so ``privacyRules.test.ts`` runs under plain Node;
 *     the calls are in ``privacy.ts``, which re-exports this module.
 *
 * Usage:
 *     if (!deleteAllProblem(personId, choice, reason)) await deletePersonData(scope, personId, deleteAllBody(choice, reason));
 *
 * Notes:
 *     - Deleting a person's data does not read it, so it is allowed under
 *       either admin data access setting; the API records it first.
 *     - Reason bounds match the API (5 to 500 characters after trimming).
 */
import { ACCESS_REASON_MAX, ACCESS_REASON_MIN, reasonValid } from "./adminAccessRules";

// ---------------------------------------------------------------------------
// File sharing
// ---------------------------------------------------------------------------

export type FileSharing = "members" | "admins" | "off";

export const FILE_SHARING_MODES: FileSharing[] = ["members", "admins", "off"];

const FILE_SHARING_LABELS: Record<FileSharing, string> = {
  members: "Members can share their files",
  admins: "Only admins can share",
  off: "No sharing",
};

/** A project's file sharing in words; unset reads as the default, members. */
export function fileSharingLabel(value?: string | null): string {
  return FILE_SHARING_LABELS[(value || "members") as FileSharing] ?? value ?? "";
}

const WORKFLOW_SHARING_LABELS: Record<FileSharing, string> = {
  members: "Members can share their workflows",
  admins: "Only admins can share",
  off: "No sharing",
};

/** A project's workflow sharing in words (same values as file sharing); unset reads as the default, members. */
export function workflowSharingLabel(value?: string | null): string {
  return WORKFLOW_SHARING_LABELS[(value || "members") as FileSharing] ?? value ?? "";
}

/** What Manage calls a project's setting for giving agents' own code a member's accounts. */
export const AGENT_ACCOUNTS_TITLE = "Accounts for agents' code";
/** The setting switched on, in words; also what its switch is called. */
export const AGENT_ACCOUNTS_ON = "Members may give agents' own code their accounts";

/** A project's agent-accounts setting in words. */
export function agentAccountsLabel(on: boolean): string {
  return on ? AGENT_ACCOUNTS_ON : "Off: agents' own code uses no one's accounts";
}

// ---------------------------------------------------------------------------
// Retention
// ---------------------------------------------------------------------------

export interface RetentionItem {
  store: string;
  label: string;
  /** Days kept; null means kept until deleted. */
  days?: number | null;
  set_by: string;
  /** Present when the organization's admin sets it on this page: the bounds, the platform's default, its own. */
  min_days?: number | null;
  max_days?: number | null;
  default_days?: number | null;
  own_days?: number | null;
}

/** Whether the organization's admin changes this record's period on the Privacy page. */
export function retentionEditable(item: RetentionItem): boolean {
  return typeof item.min_days === "number" && typeof item.max_days === "number";
}

/** Why the days typed cannot be saved, or null when they can; 0 (or empty) keeps the platform's default. */
export function retentionDaysProblem(item: RetentionItem, days: number | null | undefined): string | null {
  if (!days) return null;
  const min = item.min_days ?? 0;
  const max = item.max_days ?? 0;
  if (!Number.isInteger(days) || days < min || days > max) return `Choose ${min} to ${max} days, or the platform's default`;
  return null;
}

export interface RetentionResponse {
  tenant_id: string;
  project_id: string;
  items: RetentionItem[];
}

/** How long a record is kept, in words: "Until deleted", "1 day", "90 days", "730 days (2 years)". */
export function retentionPeriod(days?: number | null): string {
  if (days === null || days === undefined || days <= 0) return "Until deleted";
  if (days === 1) return "1 day";
  if (days % 365 === 0) {
    const years = days / 365;
    return `${days} days (${years} ${years === 1 ? "year" : "years"})`;
  }
  return `${days} days`;
}

// ---------------------------------------------------------------------------
// Deleting all of a person's data
// ---------------------------------------------------------------------------

export interface DeleteAllChoice {
  files: boolean;
  conversations: boolean;
  facts: boolean;
  /** Remove their connected accounts that are this project's own (a sign-in is revoked at its service). */
  accounts: boolean;
  /** Replace their id on the project's Audit rows with a one-way stand-in (the rows stay). */
  audit: boolean;
}

export const DELETE_ALL_DEFAULT: DeleteAllChoice = {
  files: true, conversations: true, facts: true, accounts: true, audit: true,
};

export interface PersonDataDeleteRequest extends DeleteAllChoice {
  reason: string;
}

export interface PersonDataDeleteResponse {
  person_id: string;
  files_deleted: number;
  files_failed: number;
  conversations_deleted: number;
  conversations_failed: number;
  facts_deleted: number;
  accounts_removed: number;
  accounts_failed: number;
  audit_redacted: boolean;
  redacted_id: string;
}

function listInWords(parts: string[]): string {
  if (parts.length <= 1) return parts.join("");
  return `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

/** What is chosen, in words: "files, conversations, memory facts and connected accounts". */
export function deleteAllWhat(choice: DeleteAllChoice): string {
  const parts: string[] = [];
  if (choice.files) parts.push("files");
  if (choice.conversations) parts.push("conversations");
  if (choice.facts) parts.push("memory facts");
  if (choice.accounts) parts.push("connected accounts");
  return listInWords(parts);
}

/** Why the form cannot be sent yet, or null when it can. */
export function deleteAllProblem(personId: string | null | undefined, choice: DeleteAllChoice, reason: string): string | null {
  if (!personId) return "Choose the person";
  if (!choice.files && !choice.conversations && !choice.facts && !choice.accounts && !choice.audit) {
    return "Choose what to delete";
  }
  if (!reasonValid(reason)) return `Give a reason of ${ACCESS_REASON_MIN} to ${ACCESS_REASON_MAX} characters`;
  return null;
}

/** The request body for a valid form. */
export function deleteAllBody(choice: DeleteAllChoice, reason: string): PersonDataDeleteRequest {
  return {
    reason: reason.trim(), files: choice.files, conversations: choice.conversations, facts: choice.facts,
    accounts: choice.accounts, audit: choice.audit,
  };
}

/** The confirmation: who, what, in which project; that it cannot be undone and is recorded first. */
export function deleteAllConfirmation(name: string, projectId: string | null | undefined, choice: DeleteAllChoice): string {
  const where = projectId ? `in project ${projectId}` : "in your project";
  const what = deleteAllWhat(choice);
  const deletes = what ? `This deletes all of ${name}'s ${what} ${where}. ` : "";
  const redacts = choice.audit
    ? `${name}'s id on the Audit rows ${where} so far, this one included, is replaced with a one-way stand-in. `
    : "";
  return (
    `${deletes}${redacts}It cannot be undone. Nothing of what is deleted is shown to you. Audit records that you ` +
    `deleted ${name}'s data, and your reason, before anything is deleted.`
  );
}

/** Whether the typed text confirms the deletion: the person's name as shown, ignoring case and outer spaces. */
export function deleteAllConfirmed(typed: string, name: string): boolean {
  const expected = name.trim().toLowerCase();
  return expected.length > 0 && typed.trim().toLowerCase() === expected;
}

function counted(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** What was deleted, in words, naming only what was chosen; a file that could not be deleted is said. */
export function deleteAllResult(result: PersonDataDeleteResponse, name: string, choice: DeleteAllChoice): string {
  const parts: string[] = [];
  if (choice.files) parts.push(counted(result.files_deleted, "file", "files"));
  if (choice.conversations) parts.push(counted(result.conversations_deleted, "conversation", "conversations"));
  if (choice.facts) parts.push(counted(result.facts_deleted, "memory fact", "memory facts"));
  if (choice.accounts) parts.push(counted(result.accounts_removed, "connected account", "connected accounts"));
  const notDeleted = [
    result.files_failed ? counted(result.files_failed, "file", "files") : "",
    result.conversations_failed ? counted(result.conversations_failed, "conversation", "conversations") : "",
    result.accounts_failed ? counted(result.accounts_failed, "connected account", "connected accounts") : "",
  ].filter(Boolean);
  const failed = notDeleted.length ? ` ${listInWords(notDeleted)} could not be deleted; try again.` : "";
  const deleted = parts.length ? `Deleted ${listInWords(parts)} of ${name}.` : "";
  const audit = !choice.audit
    ? ""
    : result.audit_redacted
      ? ` Their id on the Audit rows is being replaced with ${result.redacted_id}.`
      : " Their id on the Audit rows could not be replaced; try again.";
  return `${deleted}${failed}${audit}`.trim();
}
