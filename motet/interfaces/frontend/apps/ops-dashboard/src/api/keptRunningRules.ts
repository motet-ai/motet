/**
 * Motet - Ops Dashboard - Kept running rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     How Seats reads an organization's workspaces kept running while the
 *     rest of it sleeps (GET /api/v1/workspaces/keep-awake): each
 *     workspace in the admin's words ("The agent's own code", "Skill
 *     pdf"), the choice it was kept running for ("4 hours", "Until it
 *     finishes"), and its times ("4:30 PM", with the day when it is not
 *     today), and who keeps it running by name. Pure, so
 *     ``keptRunningRules.test.ts`` checks the wording.
 *
 * Usage:
 *     import { choiceWords, clockText, keptWorkspace } from "../api/keptRunningRules";
 *     keptWorkspace(row)          // "Skill pdf"
 *     choiceWords("until_finished") // "Until it finishes"
 *     clockText(row.ends_at)      // "4:30 PM", or "4:30 PM, Tue 24 Nov"
 */

/** One workspace kept running, as the API lists it. */
export interface KeptRunning {
  seat_id: string;
  conversation_id: string;
  bundle_id: string;
  skill_name: string;
  approved_by: string;
  approved_at: number;
  ends_at: number;
  choice: string;
  holds_sign_in: boolean;
}

/** The workspace in the admin's words; a skill's workspace by its skill, never its package. */
export function keptWorkspace(row: Pick<KeptRunning, "skill_name">): string {
  return row.skill_name ? `Skill ${row.skill_name}` : "The agent's own code";
}

/** The choice it was kept running for: "1 hour", "4 hours", "Until it finishes", or a number of seconds in hours. */
export function choiceWords(choice: string): string {
  if (choice === "until_finished") return "Until it finishes";
  const hours = /^(\d+)h$/.exec(choice);
  if (hours) return `${hours[1]} hour${hours[1] === "1" ? "" : "s"}`;
  const seconds = /^(\d+)s$/.exec(choice);
  if (seconds) {
    const minutes = Math.round(Number(seconds[1]) / 60);
    if (minutes % 60) return `${minutes} minutes`;
    return `${minutes / 60} hour${minutes === 60 ? "" : "s"}`;
  }
  return choice || "—";
}

/** A time in the reader's clock, with the day when it is not today. */
export function clockText(at: number, now: Date = new Date(), locale?: string): string {
  const when = new Date(at * 1000);
  const time = when.toLocaleTimeString(locale, { hour: "numeric", minute: "2-digit" });
  if (when.toDateString() === now.toDateString()) return time;
  return `${time}, ${when.toLocaleDateString(locale, { weekday: "short", day: "numeric", month: "short" })}`;
}

/** Who keeps it running: the name the directory gave, else the email, else the id. */
export function whoText(id: string, labels?: Record<string, { display_name?: string | null; email?: string | null }>): string {
  const label = labels?.[id];
  return label?.display_name || label?.email || id;
}

/** The conversation id shortened for a table cell. */
export function shortConversation(id: string): string {
  return id.length > 14 ? `${id.slice(0, 12)}…` : id;
}
