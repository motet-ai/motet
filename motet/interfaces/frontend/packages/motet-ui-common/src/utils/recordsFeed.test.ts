/**
 * Motet UI Common - Records feed tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Which changes concern a page, the watcher's throttle and hidden-tab
 *     rules, and the feed's parsing, live state and resync on reconnect.
 *     Run: npx tsx --test src/utils/recordsFeed.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_TASK_IDS,
  RecordsFeed,
  RecordsWatcher,
  changeConcerns,
  recordsChangeFrom,
  type RecordsChange,
} from "./recordsFeed";

const change = (records: string[], taskIds: string[] = [], resync = false): RecordsChange => ({ records, taskIds, resync });

test("recordsChangeFrom reads records.changed events only", () => {
  assert.deepEqual(
    recordsChangeFrom({ kind: "records.changed", data: { records: ["runs"], task_ids: ["t1"], resync: false } }),
    change(["runs"], ["t1"]),
  );
  assert.deepEqual(recordsChangeFrom({ kind: "records.changed", data: { resync: true } }), change([], [], true));
  assert.equal(recordsChangeFrom({ kind: "agent_turn_completed", data: {} }), null);
  assert.equal(recordsChangeFrom("keepalive"), null);
});

test("a change concerns a page by its records, and a task page by its task", () => {
  assert.equal(changeConcerns(change(["runs"]), ["runs"]), true);
  assert.equal(changeConcerns(change(["cost"]), ["runs"]), false);
  assert.equal(changeConcerns(change([], [], true), ["runs"]), true);
  assert.equal(changeConcerns(change(["runs"], ["t2"]), ["runs"], "t1"), false);
  assert.equal(changeConcerns(change(["runs"], ["t2", "t1"]), ["runs"], "t1"), true);
  const full = Array.from({ length: MAX_TASK_IDS }, (_, i) => `x${i}`);
  assert.equal(changeConcerns(change(["runs"], full), ["runs"], "t1"), true); // the list may have left it out
  assert.equal(changeConcerns(change(["approvals"]), ["runs", "approvals"], "t1"), true);
  assert.equal(changeConcerns(change(["runs"], ["t3"]), ["runs"], ["t1", "t3"]), true); // any of several
  assert.equal(changeConcerns(change(["runs"], ["t3"]), ["runs"], []), false); // following none
});

function clock() {
  let now = 0;
  const timers: { at: number; fn: () => void; id: number }[] = [];
  let next = 1;
  return {
    now: () => now,
    setTimer: (fn: () => void, ms: number) => {
      const id = next++;
      timers.push({ at: now + ms, fn, id });
      return id;
    },
    clearTimer: (id: unknown) => {
      const i = timers.findIndex((t) => t.id === id);
      if (i >= 0) timers.splice(i, 1);
    },
    advance(ms: number) {
      now += ms;
      for (const t of [...timers].sort((a, b) => a.at - b.at)) {
        if (t.at <= now) {
          timers.splice(timers.indexOf(t), 1);
          t.fn();
        }
      }
    },
    pending: () => timers.length,
  };
}

test("the watcher refetches at once, then at most every 2 s, keeping the last change", () => {
  const c = clock();
  let hidden = false;
  let calls = 0;
  const w = new RecordsWatcher({ records: ["runs"], onChange: () => calls++, ...c, isHidden: () => hidden });
  w.offer(change(["runs"]));
  assert.equal(calls, 1);
  c.advance(500);
  w.offer(change(["runs"]));
  w.offer(change(["runs"]));
  assert.equal(calls, 1); // throttled: one trailing refetch due
  assert.equal(c.pending(), 1);
  c.advance(1500);
  assert.equal(calls, 2);
  w.offer(change(["cost"]));
  c.advance(5000);
  assert.equal(calls, 2); // not its record
});

test("a hidden tab refetches once when shown, not before", () => {
  const c = clock();
  let hidden = true;
  let calls = 0;
  const w = new RecordsWatcher({ records: ["approvals"], onChange: () => calls++, ...c, isHidden: () => hidden });
  w.offer(change(["approvals"]));
  w.offer(change(["approvals"]));
  assert.equal(calls, 0);
  hidden = false;
  w.shown();
  assert.equal(calls, 1);
  w.shown();
  assert.equal(calls, 1); // nothing more pending
});

test("a trailing refetch due while the tab is hidden waits for it to be shown", () => {
  const c = clock();
  let hidden = false;
  let calls = 0;
  const w = new RecordsWatcher({ records: ["runs"], onChange: () => calls++, ...c, isHidden: () => hidden });
  w.offer(change(["runs"]));
  w.offer(change(["runs"]));
  hidden = true;
  c.advance(2000);
  assert.equal(calls, 1);
  hidden = false;
  w.shown();
  assert.equal(calls, 2);
});

function sseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

const frame = (event: unknown) => `event: event_bus\ndata: ${JSON.stringify(event)}\n\n`;

test("the feed delivers changes, goes live, and resyncs when the connection comes back", async () => {
  const urls: string[] = [];
  let connects = 0;
  const fetchImpl = (async (url: string) => {
    urls.push(url);
    connects += 1;
    if (connects === 1) {
      const half = frame({ kind: "records.changed", data: { records: ["runs"], task_ids: ["t1"] } });
      // A frame split across reads, a keepalive, and an unrelated event.
      return sseResponse([half.slice(0, 20), half.slice(20), ": keepalive\n\n", frame({ kind: "other", data: {} })]);
    }
    return new Promise<Response>(() => undefined); // the second connection stays open
  }) as unknown as typeof fetch;
  const feed = new RecordsFeed({ headers: () => ({}), tenantId: "acme", fetchImpl, reconnectMs: 5 });
  const seen: RecordsChange[] = [];
  const lives: boolean[] = [];
  feed.subscribe((c) => seen.push(c));
  feed.onLive((l) => lives.push(l));
  feed.start();
  await new Promise((r) => setTimeout(r, 50));
  feed.stop();
  assert.equal(urls[0], "/api/v1/events?event_kinds=records.changed&tenant_id=acme");
  assert.equal(connects, 2);
  assert.deepEqual(seen, [change(["runs"], ["t1"])]); // the second connect has not answered yet
  assert.deepEqual(lives, [true, false]); // live on the first connect, not after it ended
});

test("a reconnect that answers sends a resync", async () => {
  let connects = 0;
  const fetchImpl = (async () => {
    connects += 1;
    return connects <= 2 ? sseResponse([]) : new Promise<Response>(() => undefined);
  }) as unknown as typeof fetch;
  const feed = new RecordsFeed({ headers: () => ({}), fetchImpl, reconnectMs: 5 });
  const seen: RecordsChange[] = [];
  feed.subscribe((c) => seen.push(c));
  feed.start();
  await new Promise((r) => setTimeout(r, 60));
  feed.stop();
  assert.equal(connects >= 3, true);
  assert.deepEqual(seen, [change([], [], true)]); // the first connect is not a resync; the second is
});
