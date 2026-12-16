/**
 * Motet - Motet UI Common - Idle Watch
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     When a signed-in person last did anything, and what follows from it.
 *     Every Motet app in the browser stamps the person's input into one
 *     localStorage key (``recordActivity``), so a person working in one tab
 *     is active in all of them. ``IdleWatch`` reads that stamp: it warns
 *     ``warnMs`` before ``idleMs`` without input have passed, takes the
 *     warning back when input arrives, and says idle once when the time is
 *     up. An app that signs an idle person out (Administration) acts on
 *     that; an app that does not only stamps.
 *
 * Dependencies:
 *     - localStorage for the shared activity stamp (absent or blocked: the
 *       watch counts this tab's input alone)
 *
 * Usage:
 *     const watch = new IdleWatch({
 *       idleMs: 15 * 60_000, warnMs: 60_000,
 *       onWarn: (secondsLeft) => show(secondsLeft), onActive: () => hide(), onIdle: () => signOut(),
 *     });
 *     watch.start();
 *     window.addEventListener("keydown", () => watch.activity());
 *     ...
 *     watch.stop();
 *
 * Notes:
 *     - Time is read from the clock at every check, never counted in
 *       ticks: a tab the browser slowed down in the background, or a
 *       laptop that slept, is idle for as long as the clock says.
 *     - Input is stamped at most once every ``ACTIVITY_WRITE_MS``; the
 *       watch itself always has this tab's latest input.
 */

/** localStorage key of the last input in any Motet tab of this browser (epoch milliseconds). */
export const ACTIVITY_STORAGE_KEY = "motet_last_activity";
/** How often input is written to the shared stamp at most. */
export const ACTIVITY_WRITE_MS = 5_000;
/** How often a running watch looks at the clock. */
export const IDLE_CHECK_MS = 1_000;

let lastWrite = 0;

/** Stamp input now for every Motet tab; written at most once every ``ACTIVITY_WRITE_MS``. */
export function recordActivity(now: number = Date.now()): void {
  if (now - lastWrite < ACTIVITY_WRITE_MS) return;
  lastWrite = now;
  try {
    localStorage.setItem(ACTIVITY_STORAGE_KEY, String(now));
  } catch {
    // Private mode or blocked storage: each tab counts its own input.
  }
}

/** The last input any Motet tab stamped; 0 when there is none or storage is blocked. */
export function lastSharedActivity(): number {
  try {
    const value = Number(localStorage.getItem(ACTIVITY_STORAGE_KEY));
    return Number.isFinite(value) ? value : 0;
  } catch {
    return 0;
  }
}

export interface IdleWatchOptions {
  /** Time without input after which the person is idle. */
  idleMs: number;
  /** How long before that the warning starts. */
  warnMs: number;
  /** The warning shows, or its countdown moved: whole seconds until idle. */
  onWarn: (secondsLeft: number) => void;
  /** Input arrived while the warning showed. */
  onActive: () => void;
  /** The time is up. Called once; the watch stops. */
  onIdle: () => void;
  /** Test seams. */
  now?: () => number;
  shared?: () => number;
  record?: (now: number) => void;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
}

/** Warns before, and reports, ``idleMs`` without input in any Motet tab. */
export class IdleWatch {
  private readonly opts: Required<IdleWatchOptions>;
  private last = 0;
  private timer: unknown = null;
  private warned: number | null = null;
  private running = false;

  constructor(options: IdleWatchOptions) {
    this.opts = {
      now: () => Date.now(),
      shared: lastSharedActivity,
      record: recordActivity,
      setTimer: (fn, ms) => setInterval(fn, ms),
      clearTimer: (handle) => clearInterval(handle as ReturnType<typeof setInterval>),
      ...options,
    };
  }

  /** Begin watching from now: starting counts as input. */
  start(): void {
    if (this.running) return;
    this.running = true;
    this.warned = null;
    this.activity();
    this.timer = this.opts.setTimer(() => this.check(), IDLE_CHECK_MS);
  }

  stop(): void {
    this.running = false;
    if (this.timer !== null) this.opts.clearTimer(this.timer);
    this.timer = null;
    this.warned = null;
  }

  /** The person did something in this tab. */
  activity(): void {
    if (!this.running) return;
    this.last = this.opts.now();
    this.opts.record(this.last);
    if (this.warned !== null) {
      this.warned = null;
      this.opts.onActive();
    }
  }

  /** Milliseconds since the last input here or in another Motet tab. */
  idleFor(): number {
    return this.opts.now() - Math.max(this.last, this.opts.shared());
  }

  /** Look at the clock: warn, take the warning back, or report idle. */
  check(): void {
    if (!this.running) return;
    const left = this.opts.idleMs - this.idleFor();
    if (left <= 0) {
      this.stop();
      this.opts.onIdle();
      return;
    }
    if (left > this.opts.warnMs) {
      if (this.warned !== null) {
        // Input in another tab.
        this.warned = null;
        this.opts.onActive();
      }
      return;
    }
    const seconds = Math.ceil(left / 1000);
    if (seconds !== this.warned) {
      this.warned = seconds;
      this.opts.onWarn(seconds);
    }
  }
}
