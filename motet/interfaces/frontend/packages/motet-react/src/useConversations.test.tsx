/**
 * Motet React - Conversations Hook Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     What a conversation list draws on its first render (nothing yet, and
 *     that it is reading), and how a rename and a removal change the rows.
 *     The calls behind the hook are tested in ``@motet/client``.
 *     Run: npx tsx --test src/useConversations.test.tsx
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";

import type { ConversationItem } from "@motet/client";

import { MotetProvider } from "./MotetProvider.tsx";
import { useConversations, withTitle, withoutConversation } from "./useConversations.ts";

const row = (id: string, title: string): ConversationItem => ({
  id, title, created_at: 1, updated_at: 2, parent_conversation_id: null,
});

function List() {
  const { conversations, loading, error, signedOut } = useConversations();
  return <ul data-loading={loading} data-error={error !== null} data-signed-out={signedOut}>{conversations.length}</ul>;
}

test("a list starts empty and reading", () => {
  const html = renderToStaticMarkup(<MotetProvider access={{ headers: {} }}><List /></MotetProvider>);
  assert.equal(html, '<ul data-loading="true" data-error="false" data-signed-out="false">0</ul>');
});

test("a rename changes that row's title and no other", () => {
  const rows = [row("a", "First"), row("b", "Second")];
  assert.deepEqual(withTitle(rows, "b", "Renamed").map((r) => r.title), ["First", "Renamed"]);
  assert.equal(withTitle(rows, "b", "Renamed")[0], rows[0]);
  assert.deepEqual(withTitle(rows, "zz", "Renamed"), rows);
});

test("a removal drops that row and keeps the order", () => {
  const rows = [row("a", "First"), row("b", "Second"), row("c", "Third")];
  assert.deepEqual(withoutConversation(rows, "b").map((r) => r.id), ["a", "c"]);
  assert.deepEqual(withoutConversation(rows, "zz"), rows);
});

test("a list with no provider above it says so", () => {
  assert.throws(() => renderToStaticMarkup(<List />), /MotetProvider/);
});
