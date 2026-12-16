/**
 * Motet - Ops Dashboard - Logs page rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Pure helpers for Manage › Logs and the content rule of seat logs:
 *     output of code Motet does not write (sources bundle, mcp, workspace)
 *     is the content of the person whose command produced it. The API
 *     holds back other people's content lines and counts them
 *     (``withheld``, ``withheld_why``); these say so in words and decide
 *     when a reason may be given (one command named, reason 5 to 500
 *     characters). No network here; ``logRules.test.ts`` runs under Node.
 *
 * Usage:
 *     const note = withheldNote(page.withheld, page.withheld_why, Boolean(filters.command_id));
 */

/** Sources whose lines are a person's content. */
export const CONTENT_SOURCES = ["bundle", "mcp", "workspace"] as const;

export const REASON_MIN = 5;
export const REASON_MAX = 500;

/** What a held-back count means, and what the admin can do about it; null when nothing was held back. */
export function withheldNote(withheld: number, why: string | null | undefined, oneCommand: boolean): string | null {
  if (!withheld) return null;
  const lines = withheld === 1 ? "1 line" : `${withheld} lines`;
  const what = `${lines} of other people's commands (what a bundle, MCP server or workspace printed) ${withheld === 1 ? "is" : "are"} their content and held back.`;
  if (why === "admin_access_off") return `${what} This organization's admin data access is off: only each person reads their own.`;
  if (oneCommand) return `${what} Open a case covering the person, or give a reason to read this command's lines; either is recorded in Audit.`;
  return `${what} Open a case covering the people, or filter to one command and give a reason; either is recorded in Audit.`;
}

/** Whether a reason box is offered: lines were held back for want of a case or reason, and one command is named. */
export function reasonOffered(withheld: number, why: string | null | undefined, commandId: string | undefined): boolean {
  return withheld > 0 && why === "reason_needed" && Boolean(commandId);
}

/** What is wrong with a reason, or null when it may be sent (trimmed, 5 to 500 characters). */
export function reasonProblem(reason: string): string | null {
  const text = reason.trim();
  if (text.length < REASON_MIN || text.length > REASON_MAX) return `A reason of ${REASON_MIN} to ${REASON_MAX} characters`;
  return null;
}
