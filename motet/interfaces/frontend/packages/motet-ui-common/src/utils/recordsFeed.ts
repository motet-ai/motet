/**
 * Motet UI Common - Records feed
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     A tab's one connection to ``GET /api/v1/events?event_kinds=records.changed``
 *     and the rules a page uses to refetch on it. The API sends a
 *     ``records.changed`` event when an organization's record changed
 *     (``runs``, ``approvals``, ``cost``, ...; for runs, the task ids), and
 *     one with ``resync`` after it lost messages. A message says only that
 *     a record changed: the page refetches it through its own API.
 *
 *     ``RecordsFeed`` holds the connection: it reconnects with a growing
 *     delay, tells its listeners ``live`` while connected, and hands them a
 *     resync change whenever the connection comes back (messages may have
 *     been missed meanwhile). ``RecordsWatcher`` decides when a page
 *     refetches: on a change that names one of its records (and, for a
 *     page that follows one task, names that task), at most once every
 *     ``minIntervalMs`` (trailing, so the last change is never lost), and
 *     not while the tab is hidden (once when it is shown).
 *
 * Dependencies:
 *     - chatSse.consumeChatSse: reading the SSE frames
 *
 * Usage:
 *     const feed = new RecordsFeed({ headers: () => buildHeaders(auth), tenantId: "acme" });
 *     feed.start();
 *     const watcher = new RecordsWatcher({ records: ["runs"], onChange: () => refetch() });
 *     const off = feed.subscribe((change) => watcher.offer(change));
 *     // later: off(); watcher.dispose(); feed.stop();
 *
 * Notes:
 *     - The API names at most ``MAX_TASK_IDS`` task ids in a message; a
 *       message naming that many may have left a task out, so a page
 *       following one task refetches on it too.
 *     - Pages keep a slow fallback poll (``RECORDS_FALLBACK_MS``) while the
 *       feed is live, and their own interval while it is not.
 */
import { consumeChatSse } from "@motet/client";

/** The event kind the API delivers a record change as. */
export const RECORDS_CHANGED = "records.changed";
/** Task ids the API names in one message at most. */
export const MAX_TASK_IDS = 50;
/** A page's poll while the feed is live: the push does the rest. */
export const RECORDS_FALLBACK_MS = 60_000;
/** A page's poll: once a minute while the feed is live, ``ms`` (or none) otherwise. */
export function pollEvery<T extends number | false>(live: boolean, ms: T): number | T {
  return live ? RECORDS_FALLBACK_MS : ms;
}

/** At most one refetch per page this often: the ingest's interval. */
export const RECORDS_MIN_INTERVAL_MS = 2_000;

export interface RecordsChange {
  /** The records that changed (``runs``, ``approvals``, ...); empty on a resync. */
  records: string[];
  /** For ``runs``: the tasks written (at most ``MAX_TASK_IDS``). */
  taskIds: string[];
  /** Messages may have been missed: refetch whatever is shown. */
  resync: boolean;
}

export type RecordsListener = (change: RecordsChange) => void;
export type LiveListener = (live: boolean) => void;

/** A ``records.changed`` event's ``data`` as a change; null for any other event. */
export function recordsChangeFrom(event: unknown): RecordsChange | null {
  if (!event || typeof event !== "object") return null;
  const e = event as { kind?: unknown; data?: Record<string, unknown> };
  if (e.kind !== RECORDS_CHANGED) return null;
  const data = e.data && typeof e.data === "object" ? e.data : {};
  const strings = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
  return { records: strings(data.records), taskIds: strings(data.task_ids), resync: data.resync === true };
}

/** A page following one task, or any of several; null follows every task. */
export type FollowedTasks = string | readonly string[] | null;

/** Whether ``change`` concerns a page showing ``records`` (and, if given, following ``tasks``). */
export function changeConcerns(change: RecordsChange, records: readonly string[], tasks?: FollowedTasks): boolean {
  if (change.resync) return true;
  if (!change.records.some((r) => records.includes(r))) return false;
  if (tasks === null || tasks === undefined) return true;
  const followed = typeof tasks === "string" ? [tasks] : tasks;
  // Only runs name tasks; another record the page shows concerns it whole.
  const others = change.records.some((r) => r !== "runs" && records.includes(r));
  return others || change.taskIds.some((t) => followed.includes(t)) || change.taskIds.length >= MAX_TASK_IDS;
}

export interface RecordsFeedOptions {
  /** Headers for each connect, read then (so a refreshed token is used). */
  headers: () => Record<string, string>;
  /** The organization to follow; omitted, the caller's own. */
  tenantId?: string | null;
  endpoint?: string;
  fetchImpl?: typeof fetch;
  /** First reconnect delay; it doubles up to ``maxReconnectMs``. */
  reconnectMs?: number;
  maxReconnectMs?: number;
}

/** One connection for a tab, shared by every page in it. */
export class RecordsFeed {
  private readonly opts: Required<Omit<RecordsFeedOptions, "tenantId">> & { tenantId: string | null };
  private readonly listeners = new Set<RecordsListener>();
  private readonly liveListeners = new Set<LiveListener>();
  private ctrl: AbortController | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private running = false;
  private connectedOnce = false;
  private delay: number;
  live = false;

  constructor(options: RecordsFeedOptions) {
    this.opts = {
      endpoint: "/api/v1/events",
      fetchImpl: (...args) => fetch(...args),
      reconnectMs: 2_000,
      maxReconnectMs: 60_000,
      ...options,
      tenantId: options.tenantId ?? null,
    };
    this.delay = this.opts.reconnectMs;
  }

  /** The URL the feed connects to. */
  get url(): string {
    const params = new URLSearchParams({ event_kinds: RECORDS_CHANGED });
    if (this.opts.tenantId) params.set("tenant_id", this.opts.tenantId);
    return `${this.opts.endpoint}?${params.toString()}`;
  }

  subscribe(listener: RecordsListener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  onLive(listener: LiveListener): () => void {
    this.liveListeners.add(listener);
    return () => this.liveListeners.delete(listener);
  }

  start(): void {
    if (this.running) return;
    this.running = true;
    void this.connect();
  }

  stop(): void {
    this.running = false;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    this.ctrl?.abort();
    this.ctrl = null;
    this.setLive(false);
  }

  private setLive(live: boolean): void {
    if (this.live === live) return;
    this.live = live;
    this.liveListeners.forEach((l) => l(live));
  }

  private emit(change: RecordsChange): void {
    this.listeners.forEach((l) => l(change));
  }

  private retry(): void {
    this.setLive(false);
    if (!this.running) return;
    this.timer = setTimeout(() => void this.connect(), this.delay);
    this.delay = Math.min(this.delay * 2, this.opts.maxReconnectMs);
  }

  private async connect(): Promise<void> {
    if (!this.running) return;
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    try {
      const resp = await this.opts.fetchImpl(this.url, { headers: this.opts.headers(), signal: ctrl.signal });
      if (!resp.ok || !resp.body) {
        this.retry();
        return;
      }
      this.delay = this.opts.reconnectMs;
      this.setLive(true);
      // Back after a gap: whatever changed meanwhile was not heard.
      if (this.connectedOnce) this.emit({ records: [], taskIds: [], resync: true });
      this.connectedOnce = true;
      await consumeChatSse(resp, (ev) => {
        const change = ev.event === "event_bus" ? recordsChangeFrom(ev.data) : null;
        if (change) this.emit(change);
      }, ctrl.signal);
    } catch (err) {
      if (ctrl.signal.aborted) return;
      console.warn("Records feed lost its connection", err);
    }
    if (this.ctrl === ctrl && !ctrl.signal.aborted) this.retry();
  }
}

export interface RecordsWatcherOptions {
  records: readonly string[];
  onChange: () => void;
  /** A page following a task (or several): runs messages concern it only when they name one. */
  taskId?: FollowedTasks;
  minIntervalMs?: number;
  now?: () => number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
  isHidden?: () => boolean;
}

/** When one page refetches: on its own changes, at most every ``minIntervalMs``, never while hidden. */
export class RecordsWatcher {
  private readonly opts: Required<Omit<RecordsWatcherOptions, "taskId">> & { taskId: FollowedTasks };
  private last = Number.NEGATIVE_INFINITY;
  private timer: unknown = null;
  private pendingWhileHidden = false;

  constructor(options: RecordsWatcherOptions) {
    this.opts = {
      minIntervalMs: RECORDS_MIN_INTERVAL_MS,
      now: () => Date.now(),
      setTimer: (fn, ms) => setTimeout(fn, ms),
      clearTimer: (h) => clearTimeout(h as ReturnType<typeof setTimeout>),
      isHidden: () => typeof document !== "undefined" && document.visibilityState === "hidden",
      ...options,
      taskId: options.taskId ?? null,
    };
  }

  /** A change from the feed: refetch now, later (throttled), or when the tab is shown. */
  offer(change: RecordsChange): void {
    if (changeConcerns(change, this.opts.records, this.opts.taskId)) this.request();
  }

  /** The tab was shown: refetch once if a change came while it was hidden. */
  shown(): void {
    if (!this.pendingWhileHidden) return;
    this.pendingWhileHidden = false;
    this.request();
  }

  dispose(): void {
    if (this.timer !== null) this.opts.clearTimer(this.timer);
    this.timer = null;
  }

  private request(): void {
    if (this.opts.isHidden()) {
      this.pendingWhileHidden = true;
      return;
    }
    if (this.timer !== null) return; // a trailing refetch is already due
    const wait = this.last + this.opts.minIntervalMs - this.opts.now();
    if (wait <= 0) {
      this.fire();
      return;
    }
    this.timer = this.opts.setTimer(() => {
      this.timer = null;
      if (this.opts.isHidden()) {
        this.pendingWhileHidden = true;
        return;
      }
      this.fire();
    }, wait);
  }

  private fire(): void {
    this.last = this.opts.now();
    this.opts.onChange();
  }
}
