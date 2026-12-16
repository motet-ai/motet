/**
 * Motet - Motet UI Common - Idle Watch Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The idle watch warns before the idle time, counts down, takes the
 *     warning back on input here or in another tab, reports idle once and
 *     stops, and reads the clock rather than counting ticks. Input is
 *     stamped for other tabs at most once every few seconds.
 *     Run: npx tsx --test src/utils/idleWatch.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { ACTIVITY_STORAGE_KEY, ACTIVITY_WRITE_MS, IdleWatch, lastSharedActivity, recordActivity } from "./idleWatch";

const MINUTE = 60_000;

function harness(idleMs = 15 * MINUTE, warnMs = MINUTE) {
  const state = { now: 1_000_000, shared: 0, events: [] as string[], ticking: false };
  const watch = new IdleWatch({
    idleMs,
    warnMs,
    onWarn: (seconds) => state.events.push(`warn:${seconds}`),
    onActive: () => state.events.push("active"),
    onIdle: () => state.events.push("idle"),
    now: () => state.now,
    shared: () => state.shared,
    record: (now) => { state.shared = now; },
    setTimer: () => { state.ticking = true; return 1; },
    clearTimer: () => { state.ticking = false; },
  });
  const after = (ms: number) => { state.now += ms; watch.check(); };
  return { state, watch, after };
}

test("nothing happens before the warning time", () => {
  const { state, watch, after } = harness();
  watch.start();
  after(13 * MINUTE);
  assert.deepEqual(state.events, []);
  assert.equal(state.ticking, true);
});

test("it warns a minute before, counts down, then reports idle once and stops", () => {
  const { state, watch, after } = harness();
  watch.start();
  after(14 * MINUTE);
  after(500);
  after(500);
  assert.deepEqual(state.events, ["warn:60", "warn:59"]);
  after(59 * 1000);
  assert.equal(state.events.at(-1), "idle");
  assert.equal(state.ticking, false);
  after(MINUTE);
  assert.equal(state.events.filter((e) => e === "idle").length, 1);
});

test("input while the warning shows takes it back and starts the time again", () => {
  const { state, watch, after } = harness();
  watch.start();
  after(14 * MINUTE + 30_000);
  watch.activity();
  assert.deepEqual(state.events, ["warn:30", "active"]);
  after(14 * MINUTE - 1000);
  assert.deepEqual(state.events, ["warn:30", "active"]);
  after(1000);
  assert.equal(state.events.at(-1), "warn:60");
});

test("input in another tab counts", () => {
  const { state, watch, after } = harness();
  watch.start();
  after(14 * MINUTE + 10_000);
  assert.equal(state.events.at(-1), "warn:50");
  state.shared = state.now;  // another tab stamped input
  after(1000);
  assert.equal(state.events.at(-1), "active");
  after(13 * MINUTE);
  assert.equal(state.events.filter((e) => e === "idle").length, 0);
});

test("a clock that jumped past the idle time is idle at the next look", () => {
  const { state, watch, after } = harness();
  watch.start();
  after(3 * 60 * MINUTE);  // the laptop slept
  assert.deepEqual(state.events, ["idle"]);
});

test("a stopped watch ignores input and checks", () => {
  const { state, watch, after } = harness();
  watch.start();
  watch.stop();
  watch.activity();
  after(60 * MINUTE);
  assert.deepEqual(state.events, []);
});

test("input is stamped for other tabs at most once every few seconds", () => {
  const store = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value); },
      removeItem: (key: string) => { store.delete(key); },
    },
  });
  assert.equal(lastSharedActivity(), 0);
  recordActivity(50_000);
  recordActivity(50_000 + ACTIVITY_WRITE_MS - 1);
  assert.equal(store.get(ACTIVITY_STORAGE_KEY), "50000");
  recordActivity(50_000 + ACTIVITY_WRITE_MS);
  assert.equal(lastSharedActivity(), 50_000 + ACTIVITY_WRITE_MS);
});
