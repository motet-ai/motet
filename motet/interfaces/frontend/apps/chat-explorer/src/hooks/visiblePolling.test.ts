/**
 * Motet - Chat Explorer - Polling While the Page Shows Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-16
 *
 * Description:
 *     A panel's polling sends nothing while its page is hidden and loads
 *     at once when the page shows again.
 *
 * Usage:
 *     npx tsx --test src/hooks/visiblePolling.test.ts
 */
import assert from "node:assert/strict";
import { mock, test } from "node:test";
import { pollWhileVisible, type PageVisibility } from "./visiblePolling";

function fakePage(state: string) {
  const listeners = new Set<() => void>();
  const page: PageVisibility & { set(next: string): void; listening(): number } = {
    visibilityState: state,
    addEventListener: (_type, listener) => void listeners.add(listener),
    removeEventListener: (_type, listener) => void listeners.delete(listener),
    set(next: string) {
      page.visibilityState = next;
      listeners.forEach((listener) => listener());
    },
    listening: () => listeners.size,
  };
  return page;
}

test("loads now and every interval while the page shows", () => {
  mock.timers.enable({ apis: ["setInterval"] });
  try {
    let loads = 0;
    const stop = pollWhileVisible(() => { loads += 1; }, 1000, fakePage("visible"));
    assert.equal(loads, 1);
    mock.timers.tick(3000);
    assert.equal(loads, 4);
    stop();
    mock.timers.tick(3000);
    assert.equal(loads, 4);
  } finally {
    mock.timers.reset();
  }
});

test("a hidden page sends nothing and a shown one loads at once", () => {
  mock.timers.enable({ apis: ["setInterval"] });
  try {
    let loads = 0;
    const page = fakePage("visible");
    const stop = pollWhileVisible(() => { loads += 1; }, 1000, page);
    mock.timers.tick(1000);
    assert.equal(loads, 2);
    page.set("hidden");
    mock.timers.tick(60_000);
    assert.equal(loads, 2);
    page.set("visible");
    assert.equal(loads, 3);
    mock.timers.tick(999);
    assert.equal(loads, 3);
    mock.timers.tick(1);
    assert.equal(loads, 4);
    stop();
    assert.equal(page.listening(), 0);
  } finally {
    mock.timers.reset();
  }
});

test("a page that starts hidden waits until it shows", () => {
  mock.timers.enable({ apis: ["setInterval"] });
  try {
    let loads = 0;
    const page = fakePage("hidden");
    const stop = pollWhileVisible(() => { loads += 1; }, 1000, page);
    mock.timers.tick(5000);
    assert.equal(loads, 0);
    page.set("visible");
    assert.equal(loads, 1);
    stop();
  } finally {
    mock.timers.reset();
  }
});

test("with no document the page counts as showing", () => {
  mock.timers.enable({ apis: ["setInterval"] });
  try {
    let loads = 0;
    const stop = pollWhileVisible(() => { loads += 1; }, 1000, undefined);
    mock.timers.tick(2000);
    assert.equal(loads, 3);
    stop();
  } finally {
    mock.timers.reset();
  }
});
