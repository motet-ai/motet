/**
 * Motet Client - Approval Watcher
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The person's approvals in one conversation, as a chat view keeps them:
 *     it looks for waiting requests, reads what the person is asked to allow,
 *     sends their decision, and then has the chat show the turn the decision
 *     resumed (``follow``), or read the conversation again when that turn
 *     cannot be followed (``reload``). The state object is replaced on change,
 *     so it fits a store subscription, as ``ChatSession``'s does.
 *
 * Dependencies:
 *     - ../api/approvals: the requests, their calls and the decision
 *
 * Usage:
 *     const watcher = new ApprovalWatcher({ access, conversationId,
 *       follow: session.followResumed, reload: () => void session.load() });
 *     const stop = watcher.subscribe(() => render(watcher.getState()));
 *     watcher.setBusy(session.getState().busy);    // on each change of the chat: a turn that ends is looked at
 *     await watcher.decide(approvalId, "approve");
 *
 * Notes:
 *     - A request reaches the approvals record a few seconds after its turn
 *       ends, so it looks a few times after a turn (``SETTLE_MS``), then every
 *       ``POLL_MS`` while one waits. An app with a records feed calls
 *       ``refresh`` on an ``approvals`` change and ``setLive(true)``, and the
 *       looks slow to ``LIVE_POLL_MS``
 *     - A decided request stays in the state while the chat follows its
 *       resumed turn, and goes when the follow ends; one it does not follow (a
 *       sub-agent's, a turn of another chat, a stream that cannot be read)
 *       goes once ``turnKey`` changes, after timed reloads
 *     - ``awaitedTasks`` are decided requests' tasks the chat does not follow:
 *       an app with a records feed reloads when a run of one changes
 *     - Nothing runs until something subscribes, and the last unsubscribe
 *       stops every timer
 */

import {
  approvalDetail, callsOf, commandsOf, decideApproval, decidedSince, myApprovals, resumedTasks, youDecide,
  type WaitingCall, type WaitingCommand,
} from "../api/approvals.ts";
import type { AccessSource } from "../api/access.ts";
import type { ApprovalView } from "../types/approvals.ts";

export type ApprovalWatcherOptions = {
  access: AccessSource;
  conversationId: string;
  /** Show a resumed turn (its task) as it runs, continuing the reply it paused in; resolve false when it cannot. */
  follow?: (taskId: string) => Promise<boolean>;
  /** Read the conversation again, so the reply of a turn that was not followed appears. */
  reload?: () => void;
  /** The chat's state now (see ``setTurnKey``). */
  turnKey?: number;
};

/** What the person decides on one request. */
export type ApprovalDecision = {
  /** Commands on their device and other tools' calls; empty until ``loaded``. */
  commands: WaitingCommand[];
  calls: WaitingCall[];
  loaded: boolean;
  /** Their decision is being sent. */
  deciding: boolean;
  /** Why the request could not be read, or the decision did not go through; "" otherwise. */
  error: string;
};

export type ApprovalItem = {
  approval: ApprovalView;
  /** Set while the person decides it (``youDecide``); null when it waits for others or is decided. */
  decision: ApprovalDecision | null;
};

export type ApprovalWatcherState = {
  approvals: ApprovalItem[];
  awaitedTasks: string[];
};

const EMPTY: ApprovalWatcherState = { approvals: [], awaitedTasks: [] };
const UNREAD: ApprovalDecision = { commands: [], calls: [], loaded: false, deciding: false, error: "" };
const NOT_READ = "The command could not be loaded; try again in a moment.";
const NOT_SENT = "Your decision did not go through; try again.";

/** Without the records feed: look while a request waits this often. */
export const POLL_MS = 10_000;
/** With the app's records feed connected (``setLive``), the slow look kept while a request waits. */
export const LIVE_POLL_MS = 60_000;
/** Without the records feed, after a turn ends: look again at these delays while nothing is found. */
export const SETTLE_MS = [2_000, 5_000, 10_000];
/** Without the records feed: a sub-agent's decision resumes it first, then its parent turn; reload for a few minutes. */
export const RELOADS_MS = [4_000, 10_000, 20_000, 40_000, 60_000, 90_000, 120_000, 180_000];
/** With the feed: the resumed task's rows reload the chat; these reloads catch a parent turn resumed after it. */
export const FALLBACK_RELOADS_MS = [60_000, 120_000, 180_000];

/**
 * When the card looks again after a look found ``items`` (``settled`` settle looks done since the turn
 * ended), or null for not until something changes. With the feed live a request's arrival and its
 * decision each send an ``approvals`` change, so the card only keeps a slow look while one waits.
 */
export function nextLookMs(items: ApprovalView[], settled: number, live: boolean): number | null {
  if (items.some((a) => a.status === "pending")) return live ? LIVE_POLL_MS : POLL_MS;
  if (!live && items.length === 0 && settled < SETTLE_MS.length) return SETTLE_MS[settled];
  return null;
}

/** The timed reloads after a decision: a short fallback with the feed live, else the full set. */
export function reloadsAfterDecision(live: boolean): number[] {
  return live ? FALLBACK_RELOADS_MS : RELOADS_MS;
}

/**
 * True when the chat can show the turn a decided request resumed as it runs: the request names the task it
 * resumed under, and that task is the conversation's turn (a turn's call, or a workflow step the turn waits
 * on). A sub-agent's request resumes the sub-agent first and its parent turn under another task, so the chat
 * reloads for that one, and for a turn of another chat (one this chat asked).
 */
export function isFollowable(a: ApprovalView, shownId?: string | null): boolean {
  return a.status !== "pending" && Boolean(a.resume_task_id) && a.waits !== "subagent" && !isAskedTurn(a, shownId);
}

/** True for a request raised by a turn of another chat, which this chat waits on. */
export function isAskedTurn(a: ApprovalView, shownId?: string | null): boolean {
  return Boolean(shownId) && a.waits !== "subagent" && Boolean(a.conversation_id) && a.conversation_id !== shownId;
}

/** The resumed tasks of ``items`` the chat can show as they run and is not showing yet. */
export function followableResumes(
  items: ApprovalView[], following: ReadonlySet<string>, shownId?: string | null,
): string[] {
  const out: string[] = [];
  for (const a of items) {
    const task = String(a.resume_task_id || "").trim();
    if (isFollowable(a, shownId) && task && !following.has(task) && !out.includes(task)) out.push(task);
  }
  return out;
}

/**
 * What the card shows after a look: every waiting request, and a decided one it showed before while its turn
 * goes on. A decided request whose resumed turn the chat follows stays until that follow ends
 * (``withoutResumed``); one it does not follow stays until the chat changes (``turnKey``: a reload that adds to
 * it, or the person's next message) after the look that first saw it decided. ``decidedAt`` records that look's
 * ``turnKey`` for each decided request; the caller keeps it for the conversation.
 */
export function stillShown(
  recent: ApprovalView[], shown: ApprovalView[], following: ReadonlySet<string>, decidedAt: Map<string, number>,
  turnKey: number,
): ApprovalView[] {
  return recent.filter((a) => {
    if (a.status === "pending") return true;
    if (!shown.some((p) => p.approval_id === a.approval_id)) return false;
    if (!decidedAt.has(a.approval_id)) decidedAt.set(a.approval_id, turnKey);
    const task = String(a.resume_task_id || "").trim();
    if (task && following.has(task)) return true;
    return decidedAt.get(a.approval_id) === turnKey;
  });
}

/** The card once the chat has shown ``taskId``'s resumed turn to its end: the requests it resumed are done. */
export function withoutResumed(shown: ApprovalView[], taskId: string): ApprovalView[] {
  return shown.filter((a) => a.status === "pending" || String(a.resume_task_id || "").trim() !== taskId);
}

export class ApprovalWatcher {
  private readonly options: ApprovalWatcherOptions;
  private shown: ApprovalView[] = [];
  /** Resumed tasks the chat shows as they run, or showed. */
  private readonly following = new Set<string>();
  /** Every task a decided request resumed under. */
  private readonly resumed = new Set<string>();
  /** The turnKey of the look that first saw each request decided (``stillShown``). */
  private readonly decidedAt = new Map<string, number>();
  private readonly decisions = new Map<string, ApprovalDecision>();
  private live = false;
  private busy = false;
  private turnKey: number;
  /** Counts looks: an answer to an earlier one is dropped. */
  private generation = 0;
  private settled = 0;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private reloads: ReturnType<typeof setTimeout>[] = [];
  private state = EMPTY;
  private readonly listeners = new Set<() => void>();

  constructor(options: ApprovalWatcherOptions) {
    this.options = options;
    this.turnKey = options.turnKey ?? 0;
  }

  /** Call ``listener`` after each change; the first subscriber starts the looking. Returns the unsubscribe. */
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    if (this.listeners.size === 1) this.refresh();
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size === 0) this.halt();
    };
  };

  getState = (): ApprovalWatcherState => this.state;

  /** Look now: an app calls it on an ``approvals`` change of its records feed. */
  refresh = (): void => {
    if (this.listeners.size === 0) return;
    this.generation += 1;
    this.settled = 0;
    if (this.timer) clearTimeout(this.timer);
    void this.look(this.generation);
  };

  /** Whether a records feed is connected, so a change brings a look and the timers can be slow. */
  setLive = (live: boolean): void => {
    this.live = live;
  };

  /** Whether the conversation's turn is running: a turn that ends is looked at. */
  setBusy = (busy: boolean): void => {
    const ended = this.busy && !busy;
    this.busy = busy;
    if (ended) this.refresh();
  };

  /** A number that changes when the chat does (its count of messages): look again. */
  setTurnKey = (turnKey: number): void => {
    if (turnKey === this.turnKey) return;
    this.turnKey = turnKey;
    this.refresh();
  };

  /**
   * Approve or refuse a request the person decides; ``remember`` always allows a command's pattern on that
   * device. False when it did not go through (the decision's ``error`` says so).
   */
  decide = async (
    approvalId: string, decision: "approve" | "reject", options: { remember?: boolean; note?: string } = {},
  ): Promise<boolean> => {
    this.change(approvalId, { deciding: true, error: "" });
    try {
      await decideApproval(this.options.access, approvalId, decision, options);
    } catch {
      this.change(approvalId, { deciding: false, error: NOT_SENT });
      return false;
    }
    this.change(approvalId, { deciding: false });
    this.refresh();
    return true;
  };

  private async look(generation: number): Promise<void> {
    const { conversationId, follow } = this.options;
    try {
      const { approvals } = await myApprovals(this.options.access, conversationId);
      if (generation !== this.generation) return;
      const recent = approvals.filter(
        (a) => a.status === "pending" || this.shown.some((p) => p.approval_id === a.approval_id));
      const unfollowed = decidedSince(this.shown, recent).filter((a) => !follow || !isFollowable(a, conversationId));
      if (unfollowed.length > 0) this.scheduleReloads(unfollowed.some((a) => isAskedTurn(a, conversationId)));
      if (follow) {
        for (const task of followableResumes(recent, this.following, conversationId)) this.followTask(follow, task);
      }
      for (const task of resumedTasks(recent)) this.resumed.add(task);
      this.shown = stillShown(recent, this.shown, this.following, this.decidedAt, this.turnKey);
      for (const a of this.shown.filter(youDecide)) {
        const known = this.decisions.get(a.approval_id);
        if (!known || (!known.loaded && known.error)) void this.read(a.approval_id);
      }
      this.publish();
      const wait = nextLookMs(this.shown, this.settled, this.live);
      if (wait !== null && this.shown.length === 0) this.settled += 1;
      this.lookAfter(wait, generation);
    } catch {
      if (generation !== this.generation) return;
      // The card is a convenience; the reply still lands in the conversation. Keep looking only while a
      // request waits (no settle looks after a failure).
      const waiting = this.shown.filter((a) => a.status === "pending");
      this.lookAfter(nextLookMs(waiting, Number.POSITIVE_INFINITY, this.live), generation);
    }
  }

  private lookAfter(ms: number | null, generation: number): void {
    if (ms === null || this.listeners.size === 0) return;
    this.timer = setTimeout(() => void this.look(generation), ms);
  }

  /** Read what the person is asked to allow. */
  private async read(approvalId: string): Promise<void> {
    this.decisions.set(approvalId, UNREAD);
    try {
      const detail = await approvalDetail(this.options.access, approvalId);
      this.change(approvalId, { commands: commandsOf(detail), calls: callsOf(detail), loaded: true });
    } catch {
      this.change(approvalId, { error: NOT_READ });
    }
  }

  private change(approvalId: string, change: Partial<ApprovalDecision>): void {
    this.decisions.set(approvalId, { ...(this.decisions.get(approvalId) ?? UNREAD), ...change });
    this.publish();
  }

  /** Show a resumed turn as it runs; when that cannot be, reload as for a request the chat does not follow. */
  private followTask(follow: (taskId: string) => Promise<boolean>, task: string): void {
    this.following.add(task);
    const fallBack = () => {
      if (this.listeners.size === 0) return;
      this.following.delete(task);
      this.options.reload?.();
      this.scheduleReloads();
      this.publish();
    };
    // The follow ran to the turn's end (or the person stopped it): the request's line is done.
    const done = () => {
      this.shown = withoutResumed(this.shown, task);
      this.publish();
    };
    follow(task).then((shown) => { if (shown) done(); else fallBack(); }, fallBack);
  }

  /** ``soon``: the reply comes from a turn that resumes later under a task the watcher does not know. */
  private scheduleReloads(soon = false): void {
    for (const ms of reloadsAfterDecision(this.live && !soon)) {
      this.reloads.push(setTimeout(() => this.options.reload?.(), ms));
    }
  }

  private halt(): void {
    this.generation += 1;
    if (this.timer) clearTimeout(this.timer);
    for (const reload of this.reloads) clearTimeout(reload);
    this.reloads = [];
  }

  private publish(): void {
    const approvals = this.shown.map((approval) => ({
      approval,
      decision: youDecide(approval) ? this.decisions.get(approval.approval_id) ?? UNREAD : null,
    }));
    const awaitedTasks = [...this.resumed].filter((task) => !this.following.has(task));
    if (approvals.length === 0 && awaitedTasks.length === 0 && this.state === EMPTY) return;
    this.state = approvals.length === 0 && awaitedTasks.length === 0 ? EMPTY : { approvals, awaitedTasks };
    this.listeners.forEach((listener) => listener());
  }
}
