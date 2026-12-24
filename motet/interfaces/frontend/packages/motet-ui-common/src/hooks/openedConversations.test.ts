/**
 * Motet UI Common - Conversations Opened On This Page Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     What stays, and what is open, when the server's list replaces the one on
 *     screen: a new conversation, one opened or written in meanwhile, one the
 *     server listed and then lost, and nothing after a sign-out.
 *
 * Dependencies:
 *     - node:test
 *
 * Usage:
 *     npx tsx --test src/hooks/openedConversations.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { OpenedConversations } from "./openedConversations";

const row = (key: string, label = "New Chat") => ({ key, label });
const keys = (list: Array<{ key: string }>) => list.map((entry) => entry.key);

/** The list after a load, and the conversation it opens. */
function arrive(opened: OpenedConversations, load: number, rows: string[], onScreen = [] as ReturnType<typeof row>[],
                wanted = {}) {
  const server = rows.map((key) => row(key, key));
  const list = [...opened.missingFrom(server, load, onScreen), ...server];
  return { list, keys: keys(list), active: opened.activeIn(list, wanted) };
}

test("a conversation started while the list loads stays, and stays open", () => {
  const opened = new OpenedConversations();
  const load = opened.beginLoad();
  opened.create(row("new"));
  const after = arrive(opened, load, ["old-1", "old-2"], [], { stored: "old-1" });
  assert.deepEqual(after.keys, ["new", "old-1", "old-2"]);
  assert.equal(after.active, "new");
});

test("it stays through every load until the server lists it, with the title it has by then", () => {
  const opened = new OpenedConversations();
  opened.create(row("new"));
  const after = arrive(opened, opened.beginLoad(), ["old"], [row("new", "Trip to Rome")]);
  assert.deepEqual(after.list[0], row("new", "Trip to Rome"));
  assert.deepEqual(arrive(opened, opened.beginLoad(), ["new", "old"]).keys, ["new", "old"]);
});

test("one the server listed and then lost is gone; an older answer that comes late does not drop it", () => {
  const opened = new OpenedConversations();
  const early = opened.beginLoad();
  opened.create(row("new"));
  arrive(opened, opened.beginLoad(), ["new", "old"]);
  assert.deepEqual(arrive(opened, early, ["old"]).keys, ["new", "old"]);
  const after = arrive(opened, opened.beginLoad(), ["old"]);
  assert.deepEqual(after.keys, ["old"]);
  assert.equal(after.active, "old");
});

test("several started during one load all stay, newest first", () => {
  const opened = new OpenedConversations();
  const load = opened.beginLoad();
  opened.create(row("first"));
  opened.create(row("second"));
  const after = arrive(opened, load, ["old"]);
  assert.deepEqual(after.keys, ["second", "first", "old"]);
  assert.equal(after.active, "second");
});

test("one opened from a link in the page stays through the running load only", () => {
  const opened = new OpenedConversations();
  const load = opened.beginLoad();
  opened.open(row("child"));
  assert.equal(arrive(opened, load, ["old"]).active, "child");
  assert.deepEqual(arrive(opened, opened.beginLoad(), ["old"]).keys, ["old"]);
});

test("one picked from the cached list stays open while the server has it", () => {
  const opened = new OpenedConversations();
  const load = opened.beginLoad();
  opened.choose("old-2");
  assert.equal(arrive(opened, load, ["old-1", "old-2"], [], { stored: "old-1" }).active, "old-2");
  assert.equal(arrive(opened, opened.beginLoad(), ["old-1"]).active, "old-1");
});

test("an untouched start-up conversation gives way; one written in stays", () => {
  const untouched = new OpenedConversations();
  assert.deepEqual(arrive(untouched, untouched.beginLoad(), ["old"], [row("start")]).keys, ["old"]);
  const used = new OpenedConversations();
  const load = used.beginLoad();
  used.write(row("start"));
  const after = arrive(used, load, ["old"], [row("start")]);
  assert.deepEqual([after.keys, after.active], [["start", "old"], "start"]);
});

test("writing in one the server listed does not keep it once it is deleted", () => {
  const opened = new OpenedConversations();
  arrive(opened, opened.beginLoad(), ["old-1", "old-2"]);
  opened.write(row("old-2"));
  assert.deepEqual(arrive(opened, opened.beginLoad(), ["old-1"], [row("old-2")]).keys, ["old-1"]);
});

test("a deleted one, and everything after a sign-out or in another project, is forgotten", () => {
  const opened = new OpenedConversations();
  opened.create(row("kept"));
  opened.create(row("deleted"));
  opened.remove("deleted");
  assert.deepEqual(arrive(opened, opened.beginLoad(), ["old"]).keys, ["kept", "old"]);
  opened.clear();
  const after = arrive(opened, opened.beginLoad(), ["old"], [row("kept")]);
  assert.deepEqual([after.keys, after.active], [["old"], "old"]);
});

test("the address goes first, then the person's choice, then what this browser had open", () => {
  const opened = new OpenedConversations();
  const list = ["a", "b", "c"].map((key) => row(key));
  assert.equal(opened.activeIn(list, { stored: "c" }), "c");
  opened.choose("b");
  assert.equal(opened.activeIn(list, { stored: "c" }), "b");
  assert.equal(opened.activeIn(list, { linked: "a", stored: "c" }), "a");
  assert.equal(opened.activeIn(list, { linked: "gone" }), "b");
  assert.equal(opened.activeIn([]), "");
});
