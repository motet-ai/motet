/**
 * Motet - Chat Explorer - Automations wording
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What the Automations panel says of the person's own schedules and saved
 *     workflows, which the client lists and changes (``mySchedules``,
 *     ``suspendSchedule``, ``myWorkflows``, ``shareWorkflow``): a schedule in
 *     a line (``scheduleTitle``), its status, how often it fires, when it
 *     fires next and how much it has run (``statusLabel``, ``whenText``,
 *     ``nextText``, ``runsText``, ``ranAtText``), the workflow it runs
 *     (``runsWorkflowText``), what "Schedule it" puts in the message box
 *     (``scheduleItPrompt``) and who can run a saved workflow
 *     (``workflowSharingText``). ``sortSchedules`` puts this chat's schedules
 *     first, then those that can still fire. All are pure, so
 *     ``automations.test.ts`` checks them.
 *
 * Dependencies:
 *     - @motet/client: the MySchedule and MyWorkflow rows, countText
 *
 * Usage:
 *     const { schedules } = await mySchedules({ headers });
 *     const rows = sortSchedules(schedules, conversationId);
 *     whenText(rows[0]);  // "Every day"
 */

import { countText, type MySchedule, type MyWorkflow } from "@motet/client";

/** Who can run a saved workflow, in words. */
export function workflowSharingText(w: Pick<MyWorkflow, "shared" | "project_id">): string {
  if (!w.shared) return "Only you can run it";
  return w.project_id ? `Shared with ${w.project_id}: everyone working there can run it`
    : "Shared with its project: everyone working there can run it";
}

/** A schedule that can still fire, or be resumed to. */
export function isLive(s: Pick<MySchedule, "status">): boolean {
  return s.status === "active" || s.status === "paused";
}

/** A schedule Resume applies to: a paused one, or one that ended failed (it starts again). */
export function canResume(s: Pick<MySchedule, "status">): boolean {
  return s.status === "paused" || s.status === "failed";
}

/** This chat's schedules first, then those that can still fire, each group in the API's order (newest first). */
export function sortSchedules<T extends Pick<MySchedule, "status" | "conversation_id">>(
  rows: T[],
  conversationId: string | null,
): T[] {
  const rank = (s: T) => (conversationId && s.conversation_id === conversationId ? 0 : 2) + (isLive(s) ? 0 : 1);
  return rows.map((s, i) => ({ s, i })).sort((a, b) => rank(a.s) - rank(b.s) || a.i - b.i).map(({ s }) => s);
}

/** The schedule in a line: its name, what it asks, or its command ("Agent turn"). */
export function scheduleTitle(s: Pick<MySchedule, "name" | "summary" | "command_type">): string {
  if (s.name?.trim()) return s.name.trim();
  if (s.summary?.trim()) return s.summary.trim();
  const words = s.command_type.replace(/^core\./, "").replace(/[._]/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "Scheduled command";
}

/** What a workflow's schedule says of the workflow it runs, by its name when the person's list has it. */
export function runsWorkflowText(
  s: Pick<MySchedule, "workflow_id">, workflows: Pick<MyWorkflow, "workflow_id" | "name">[] | null,
): string | null {
  if (!s.workflow_id) return null;
  const named = workflows?.find((w) => w.workflow_id === s.workflow_id)?.name;
  return `Runs the workflow ${named || s.workflow_id}`;
}

/** What "Schedule it" puts in the message box for a workflow: the person says when, and sends it to the agent. */
export function scheduleItPrompt(w: Pick<MyWorkflow, "workflow_id" | "name">): string {
  return `Schedule my workflow "${w.name}" (workflow_${w.workflow_id}) to run `;
}

const STATUS_LABELS: Record<string, string> = {
  active: "On",
  paused: "Paused",
  completed: "Done",
  cancelled: "Cancelled",
  failed: "Failed",
  expired: "Ended",
};

export function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status;
}

/** An API time; one without an offset is UTC. */
export function parseTime(iso: string): Date {
  return new Date(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`);
}

function dateTimeText(iso: string, locale?: string): string {
  return parseTime(iso).toLocaleString(locale, {
    weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  });
}

function everyText(seconds: number): string {
  const units: Array<[number, string, string]> = [
    [86400, "day", "days"], [3600, "hour", "hours"], [60, "minute", "minutes"], [1, "second", "seconds"],
  ];
  for (const [size, one, many] of units) {
    if (seconds % size === 0) {
      const n = seconds / size;
      return n === 1 ? `Every ${one}` : `Every ${n} ${many}`;
    }
  }
  return `Every ${seconds} seconds`;
}

/** How often it fires: "Every day", "Repeats on cron 0 9 * * 1-5", "Once, Tue 3 Nov, 09:00", "Once". */
export function whenText(
  s: Pick<MySchedule, "schedule_type" | "interval_seconds" | "cron_expression" | "scheduled_at">,
  locale?: string,
): string {
  if (s.schedule_type === "recurring") {
    if (s.interval_seconds) return everyText(s.interval_seconds);
    if (s.cron_expression) return `Repeats on cron ${s.cron_expression}`;
    return "Repeats";
  }
  return s.scheduled_at ? `Once, ${dateTimeText(s.scheduled_at, locale)}` : "Once";
}

/** When a run ran, in a schedule row's words: "on Fri 20 Nov, 09:00". */
export function ranAtText(iso: string, locale?: string): string {
  return `on ${dateTimeText(iso, locale)}`;
}

/** When it fires next, while it is on and due: "Next Tue 3 Nov, 09:00"; null otherwise. */
export function nextText(s: Pick<MySchedule, "status" | "next_execution_at">, locale?: string): string | null {
  if (s.status !== "active" || !s.next_execution_at) return null;
  return `Next ${dateTimeText(s.next_execution_at, locale)}`;
}

/** How much it has run and when it stops: "Ran 3 of 10 times · until 31 Dec", "Not run yet". */
export function runsText(
  s: Pick<MySchedule, "execution_count" | "max_executions" | "recurring_until">,
  locale?: string,
): string {
  const n = s.execution_count || 0;
  let text: string;
  if (s.max_executions) text = `Ran ${n} of ${countText(s.max_executions, "time")}`;
  else if (n === 0) text = "Not run yet";
  else text = `Ran ${countText(n, "time")}`;
  if (s.recurring_until) {
    const until = parseTime(s.recurring_until).toLocaleDateString(locale, { day: "numeric", month: "short" });
    text += ` · until ${until}`;
  }
  return text;
}
