/**
 * Motet - Ops Dashboard - A command's inputs and result
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     The shape of GET /api/v1/audit/commands/{id}/content ("Show inputs
 *     and result" in Task Flow) and what the page says about it: where the
 *     content came from (the command's working state, kept a few minutes;
 *     the activity record, kept while a case's diagnostics part recorded
 *     it) or that it is no longer kept, and what a refusal means. The API
 *     decides every read: the command's owner reads it, an admin reads
 *     another person's inside a case covering them or with a reason, and
 *     nobody else under the organization's off setting. No network here;
 *     ``commandContentRules.test.ts`` runs under Node.
 *
 * Usage:
 *     const note = contentNote(content);   // null when there is nothing to add
 */

export type ContentSource = "working_state" | "activity_record" | "none";

/** One command's content as the API returns it. */
export interface CommandContent {
  command_id: string;
  source: ContentSource;
  data?: unknown;
  result?: unknown;
  kept_until?: string | null;
  read_errors: Record<string, string>;
  /** owner, case or reason. */
  access_basis: string;
}

function when(value: string): string {
  return new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

/** What to say beside a command's content: where it came from, what did not open, or that it is gone. */
export function contentNote(content: CommandContent): string | null {
  const unreadable = Object.keys(content.read_errors ?? {});
  const broken = unreadable.length ? ` Stored but could not be opened: ${unreadable.join(", ")}.` : "";
  if (content.source === "none") {
    return (
      "No longer kept: a command's inputs and result last a few minutes after it runs, longer only while a case's " +
      "diagnostics part records its scope." + broken
    );
  }
  if (content.source === "activity_record") {
    const until = content.kept_until ? ` until ${when(content.kept_until)}` : "";
    return `From the activity record (a case's diagnostics recorded it), kept${until}.${broken}`;
  }
  return broken ? broken.trim() : null;
}

/** What a refusal of "Show inputs and result" means, by the API's code; null for any other failure. */
export function refusalNote(code: string | null | undefined): string | null {
  if (code === "reason_needed") return "This command ran for another person: open a case covering them, or give a reason.";
  if (code === "admin_access_off") {
    return "This command ran for another person, and this organization's admin data access is off: only they read it.";
  }
  return null;
}
