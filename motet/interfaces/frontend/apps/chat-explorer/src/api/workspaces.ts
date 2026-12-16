/**
 * Motet - Chat Explorer - Workspaces wording
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What the Workspace view and the thread's keep-running card say of the
 *     workspaces the client reads and changes (``conversationWorkspaces``,
 *     ``keepRunning``, ``ownWorkspaces``): a workspace in words
 *     (``workspaceLabel``, ``ownWorkspaceLabel``), the disk it used of its
 *     limit (``usageText``), when it goes (``lifeText``, ``ownLifeText``),
 *     what Keep running offers under the organization's cap
 *     (``keepRunningChoices``), until when a workspace is kept running
 *     (``keptRunningText``) and the chat's one line for a keep-awake that
 *     ended (``endedLine``), with where its dismissal is remembered in this
 *     browser (``endedKey``). All are pure, so ``workspaces.test.ts`` checks
 *     the wording.
 *
 * Dependencies:
 *     - @motet/client: the workspace and keep-awake types, countText
 *
 * Usage:
 *     const { workspaces, keep_awake } = await conversationWorkspaces({ headers }, conversationId);
 *     workspaceLabel(workspaces[0]);     // "The agent's own code"
 *     keepRunningChoices(keep_awake);    // [{ choice: "1h", label: "1 hour" }, …]
 */

import {
  countText, type ConversationWorkspace, type KeepAwakeEnded, type KeepAwakeSetting, type OwnWorkspace,
} from "@motet/client";

/** A duration in words: "1 hour", "8 hours", "90 minutes". */
export function hoursText(seconds: number): string {
  const minutes = Math.round(seconds / 60);
  if (minutes % 60) return `${minutes} minutes`;
  const hours = minutes / 60;
  return `${hours} hour${hours === 1 ? "" : "s"}`;
}

/**
 * What Keep running offers, each held to the organization's cap: the timed choices that fit under it (one the cap
 * cuts short is offered as the cap, once), then "Until it finishes", which lasts at most the cap.
 */
export function keepRunningChoices(setting: Pick<KeepAwakeSetting, "cap_seconds">): { choice: string; label: string }[] {
  const timed: [string, number][] = [["1h", 3600], ["4h", 4 * 3600], ["8h", 8 * 3600]];
  const offered: { choice: string; label: string }[] = [];
  const seen = new Set<number>();
  for (const [choice, seconds] of timed) {
    const held = Math.min(seconds, setting.cap_seconds);
    if (seen.has(held)) continue;
    seen.add(held);
    offered.push({ choice, label: hoursText(held) });
  }
  offered.push({ choice: "until_finished", label: `Until it finishes (at most ${hoursText(setting.cap_seconds)})` });
  return offered;
}

/** The quiet line of a workspace kept running: "Kept running until 4:30 PM", with the day when it is not today. */
export function keptRunningText(until: number, now: Date = new Date(), locale?: string): string {
  const end = new Date(until * 1000);
  const time = end.toLocaleTimeString(locale, { hour: "numeric", minute: "2-digit" });
  if (end.toDateString() === now.toDateString()) return `Kept running until ${time}`;
  const day = end.toLocaleDateString(locale, { weekday: "short", day: "numeric", month: "short" });
  return `Kept running until ${time} on ${day}`;
}

function clockText(at: number, now: Date, locale?: string): string {
  const when = new Date(at * 1000);
  const time = when.toLocaleTimeString(locale, { hour: "numeric", minute: "2-digit" });
  if (when.toDateString() === now.toDateString()) return time;
  return `${time} on ${when.toLocaleDateString(locale, { weekday: "short", day: "numeric", month: "short" })}`;
}

/**
 * The chat's one line on a keep-awake that ended, for the person's return: "Your job finished at 3:12 PM." or
 * "Keep running ended at 6:00 PM (the time you chose); the job pauses once your organization is idle." Each is
 * true whenever it is read: the workspace is put away at the organization's next idle release, not when it ends.
 * A skill's workspace is named first.
 */
export function endedLine(
  ended: Pick<KeepAwakeEnded, "kind" | "ended_at" | "skill_name">,
  now: Date = new Date(),
  locale?: string,
): string {
  const at = clockText(ended.ended_at, now, locale);
  const lines: Record<string, string> = {
    finished: `Your job finished at ${at}.`,
    time_chosen: `Keep running ended at ${at} (the time you chose); the job pauses once your organization is idle.`,
    cap_reached: `Keep running ended at ${at} (your organization's limit); the job pauses once your organization is idle.`,
    stopped_by_person: `You stopped Keep running at ${at}; the job pauses once your organization is idle.`,
    stopped_by_admin: `An admin stopped Keep running at ${at}; the job pauses once your organization is idle.`,
    organization: `Your organization ended Keep running at ${at}; the job pauses once your organization is idle.`,
  };
  const line = lines[ended.kind] ?? `Keep running ended at ${at}; the job pauses once your organization is idle.`;
  return ended.skill_name ? `Skill ${ended.skill_name}: ${line}` : line;
}

/** Where a dismissed end line is remembered in this browser, so it is not shown again. */
export function endedKey(ended: Pick<KeepAwakeEnded, "seat_id" | "ended_at">): string {
  return `chat_explorer_keep_awake_ended:${ended.seat_id}:${Math.round(ended.ended_at)}`;
}

/** The workspace in words: "The agent's own code", "Skill pdf (acme)". */
export function workspaceLabel(w: Pick<ConversationWorkspace, "kind" | "bundle_id" | "skill_name">): string {
  if (w.kind !== "skill") return "The agent's own code";
  return w.bundle_id ? `Skill ${w.skill_name} (${w.bundle_id})` : `Skill ${w.skill_name}`;
}

/** A size in words: "512 MB", "1.2 GB". */
export function sizeText(bytes: number): string {
  if (bytes >= 1 << 30) return `${parseFloat((bytes / (1 << 30)).toFixed(1))} GB`;
  return `${Math.round(bytes / (1 << 20))} MB`;
}

/** The disk a workspace used at its last call: "1.2 GB of 5 GB used"; null before its first call. */
export function usageText(w: Pick<ConversationWorkspace, "used_bytes" | "limit_bytes">): string | null {
  if (w.used_bytes == null || !w.limit_bytes) return null;
  return `${sizeText(w.used_bytes)} of ${sizeText(w.limit_bytes)} used`;
}

/** When the workspace goes: "Parks when idle" while it runs, "Deleted on 8 Nov if unused" once parked. */
export function lifeText(
  w: Pick<ConversationWorkspace, "retires_at">,
  locale?: string,
): string {
  if (w.retires_at == null) return "Parks when idle";
  const date = new Date(w.retires_at * 1000).toLocaleDateString(locale, { day: "numeric", month: "short" });
  return `Deleted on ${date} if unused`;
}

/** A workspace of the person's own in words: its name, or "Unnamed workspace" when it cannot be read. */
export function ownWorkspaceLabel(w: Pick<OwnWorkspace, "name">): string {
  return w.name || "Unnamed workspace";
}

/** When the person's own workspace goes: "Deleted on 31 Jan if unused (90 days)". */
export function ownLifeText(w: Pick<OwnWorkspace, "retires_at" | "retire_after_days">, locale?: string): string {
  const date = new Date(w.retires_at * 1000).toLocaleDateString(locale, { day: "numeric", month: "short" });
  const days = countText(w.retire_after_days, "day");
  return `Deleted on ${date} if unused (${days})`;
}
