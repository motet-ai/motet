/**
 * Motet - Chat Explorer - Memory Panel Helper Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Unit tests for the Memory panel helpers: source labels in plain words,
 *     which facts need confirming, pinned-then-newest order, the history
 *     order, the older versions a forget also removes (transitively,
 *     without looping on a cycle), held facts to check with what they
 *     differ from, the organization's facts kept out of the person's
 *     own list, and whether every chat follows an instruction.
 *     Run: npx tsx --test src/utils/memoryFacts.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import type { Fact } from "@motet/client";
import {
  conflictsOf,
  currentFacts,
  focusAtEnd,
  factOriginLabel,
  factSourceLabel,
  heldFacts,
  confirmToApplyHint,
  instructionMark,
  instructionsOverLimit,
  isOrganizations,
  organizationFacts,
  isUnconfirmed,
  olderVersions,
  olderVersionsPhrase,
  replacedFacts,
} from "./memoryFacts";

function fact(id: string, over: Partial<Fact> = {}): Fact {
  return {
    id,
    scope: "principal",
    kind: "knowledge",
    source: "user_stated",
    status: "current",
    pinned: false,
    confidence: 1,
    sensitivity: "normal",
    created_at: "2026-10-01T10:00:00Z",
    valid_from: "2026-10-01T10:00:00Z",
    owner: "you",
    conflicts_with: [],
    supersedes: [],
    created_by: "api.memories",
    text: `fact ${id}`,
    entities: [],
    ...over,
  };
}

test("source labels are plain words", () => {
  assert.equal(factSourceLabel("user_stated"), "You told me");
  assert.equal(factSourceLabel("user_confirmed"), "You confirmed");
  assert.equal(factSourceLabel("admin"), "Your organization");
  assert.equal(factSourceLabel("inferred"), "I inferred this");
  assert.equal(factSourceLabel("something_new"), "Saved");
});

test("a bundle's project fact is shown with the bundle's name", () => {
  assert.equal(factOriginLabel({ source: "bundle", bundle_id: "acme-crm" }), "From acme-crm, for this project");
  assert.equal(factOriginLabel({ source: "admin", bundle_id: null }), "Your organization");
  assert.equal(factSourceLabel("bundle"), "An app in your organization");
});

test("inferred and tool facts need confirming; stated, confirmed and admin facts do not", () => {
  assert.equal(isUnconfirmed({ source: "inferred" }), true);
  assert.equal(isUnconfirmed({ source: "tool_result" }), true);
  assert.equal(isUnconfirmed({ source: "user_stated" }), false);
  assert.equal(isUnconfirmed({ source: "user_confirmed" }), false);
  assert.equal(isUnconfirmed({ source: "admin" }), false);
});

test("current facts list pinned first, then newest, without replaced ones", () => {
  const facts = [
    fact("old", { created_at: "2026-10-01T00:00:00Z" }),
    fact("new", { created_at: "2026-10-05T00:00:00Z" }),
    fact("pinned-old", { created_at: "2026-09-01T00:00:00Z", pinned: true }),
    fact("gone", { created_at: "2026-10-09T00:00:00Z", status: "superseded" }),
  ];
  assert.deepEqual(currentFacts(facts).map((f) => f.id), ["pinned-old", "new", "old"]);
});

test("history lists replaced facts, most recently replaced first", () => {
  const facts = [
    fact("a", { status: "superseded", valid_to: "2026-10-02T00:00:00Z" }),
    fact("b", { status: "superseded", valid_to: "2026-10-08T00:00:00Z" }),
    fact("c"),
  ];
  assert.deepEqual(replacedFacts(facts).map((f) => f.id), ["b", "a"]);
});

test("older versions follow supersedes transitively and stop on a cycle", () => {
  const facts = [
    fact("lisbon", { supersedes: ["boston"] }),
    fact("boston", { status: "superseded", supersedes: ["denver"] }),
    fact("denver", { status: "superseded", supersedes: ["lisbon"] }),
    fact("unrelated"),
  ];
  assert.deepEqual(olderVersions(facts[0], facts).map((f) => f.id), ["boston", "denver"]);
  assert.deepEqual(olderVersions(facts[3], facts), []);
});

test("older versions skip ids the panel has not loaded", () => {
  const facts = [fact("now", { supersedes: ["missing"] })];
  assert.deepEqual(olderVersions(facts[0], facts), []);
});

test("older version phrase is singular or plural", () => {
  assert.equal(olderVersionsPhrase(1), "1 older version");
  assert.equal(olderVersionsPhrase(3), "3 older versions");
});

test("held facts are listed to check, never among current facts, with what they differ from", () => {
  const stated = fact("a", { text: "You are vegetarian" });
  const held = fact("b", { status: "held", source: "inferred", conflicts_with: ["a"], text: "You eat fish" });
  const facts = [stated, held];
  assert.deepEqual(currentFacts(facts).map((f) => f.id), ["a"]);
  assert.deepEqual(heldFacts(facts).map((f) => f.id), ["b"]);
  assert.deepEqual(conflictsOf(held, facts).map((f) => f.text), ["You are vegetarian"]);
});

test("the organization's facts are their own section, read-only, not the person's", () => {
  const mine = fact("a");
  const org = fact("o", { scope: "global", owner: "organization", source: "admin" });
  const oldOrg = fact("p", { scope: "global", owner: "organization", source: "admin", status: "superseded" });
  const facts = [mine, org, oldOrg];
  assert.equal(isOrganizations(org), true);
  assert.equal(isOrganizations(mine), false);
  assert.deepEqual(currentFacts(facts).map((f) => f.id), ["a"]);
  assert.deepEqual(organizationFacts(facts).map((f) => f.id), ["o"]);
});

test("opening Edit focuses the box with the cursor after the text", () => {
  const calls: unknown[] = [];
  assert.equal(focusAtEnd({ focus: (options) => calls.push(options) }), true);
  assert.deepEqual(calls, [{ cursor: "end", preventScroll: true }]);
  assert.equal(focusAtEnd(null), false);
});

test("an instruction says whether every chat follows it, and why not", () => {
  assert.deepEqual(
    [instructionMark(fact("a", { every_turn: "applied" }))?.label, instructionMark(fact("b", { every_turn: "over_limit" }))?.label],
    ["Every chat", "Not applied"],
  );
  assert.match(instructionMark(fact("b", { every_turn: "over_limit" }))?.tip ?? "", /newest/);
  assert.match(instructionMark(fact("c", { every_turn: "off" }))?.tip ?? "", /organization/);
  // Not an instruction, or one to confirm: no mark; the confirm hint says what confirming does.
  assert.equal(instructionMark(fact("d")), null);
  assert.equal(instructionMark(fact("e", { every_turn: "unconfirmed" })), null);
  assert.match(confirmToApplyHint(fact("e", { every_turn: "unconfirmed" })) ?? "", /every chat/);
  assert.equal(confirmToApplyHint(fact("a", { every_turn: "applied" })), null);
  assert.equal(
    instructionsOverLimit([fact("a", { every_turn: "applied" }), fact("b", { every_turn: "over_limit" }), fact("d")]),
    1,
  );
});
