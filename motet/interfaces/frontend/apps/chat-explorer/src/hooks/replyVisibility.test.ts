/**
 * Motet - Chat Explorer - Reply Visibility Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-05
 *
 * Description:
 *     Unit tests for isAssistantRowShown: a turn that stops for sign-in
 *     keeps its row (the connect card) through the ``auth_required`` and
 *     ``end`` frames the stream sends, while an empty finished placeholder
 *     stays hidden.
 *     Run: npx tsx --test src/hooks/replyVisibility.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { reduceChatEvent, type ChatMessage } from "@motet/client";
import { isAssistantRowShown } from "./replyVisibility";

const AUTH = {
  service_id: "google_workspace",
  display_name: "Google Workspace",
  message: "Google Workspace requires authorization to continue.",
  authorization_endpoint: "/api/v1/oauth/google_workspace/initiate",
};

test("a turn that stops for sign-in keeps its row after the end frame", () => {
  let msg: ChatMessage = { role: "assistant", content: "", status: "loading" } as ChatMessage;
  msg = reduceChatEvent(msg, { event: "auth_required", data: AUTH }).message;
  msg = reduceChatEvent(msg, {
    event: "end",
    data: { content: "Please authorize Google Workspace to continue.", stop_reason: "auth_required", auth_required: true },
  }).message;
  assert.equal(String(msg.content || ""), "");
  assert.equal(msg.meta?.auth_required?.service_id, "google_workspace");
  assert.equal(isAssistantRowShown(msg, "success"), true);
});

test("a finished row with nothing to show stays hidden", () => {
  assert.equal(isAssistantRowShown({ role: "assistant", content: "", meta: {} }, "success"), false);
});

test("a streaming row, a row with text and a user row are shown", () => {
  assert.equal(isAssistantRowShown({ role: "assistant", content: "" }, "updating"), true);
  assert.equal(isAssistantRowShown({ role: "assistant", content: "Hi" }, "success"), true);
  assert.equal(isAssistantRowShown({ role: "user", content: "" }, "success"), true);
});

test("a row stopped before its first token is shown", () => {
  assert.equal(isAssistantRowShown({ role: "assistant", content: "", meta: { stopped: true } }, "success"), true);
});
