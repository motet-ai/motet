/**
 * Motet - Chat Explorer - Workspace Credentials tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What the Workspace view's Credentials section draws for each state
 *     of a chat's use of an entry: the words, the buttons offered and the
 *     ones that are not. The rules themselves are tested in
 *     ``@motet/client`` (``lockboxRules.test.ts``).
 *
 * Dependencies:
 *     - node:test, react-dom/server: a static render, no browser
 *     - ./WorkspaceCredentials
 *
 * Usage:
 *     npx tsx --test src/components/WorkspaceCredentials.test.tsx
 *
 * Notes:
 *     - A static render shows what is on screen before any click: a
 *       confirmation's text is not in it, only its button.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import type { LockboxEntry, LockboxUse } from "@motet/client";
import { WorkspaceCredentials } from "./WorkspaceCredentials";

const use = (consumer: string, on = true, access: "read" | "write" = "read"): LockboxUse =>
  ({ consumer, project_id: "research", allowed: true, on, access });

const github = (extra: Partial<LockboxEntry> = {}): LockboxEntry => ({
  entry: "github", title: "GitHub", description: "", kinds: ["token"], help: "",
  state: "connected", kind: "token", scope: "organization", account: "ada-lovelace", last4: "4f2a",
  reconnect_reason: "", uses: [], asked_by: [], code_reaches: "`gh` and `git` to github.com", ...extra,
});

const draw = (entries: LockboxEntry[], options: { agentAccounts?: boolean; attachedId?: string | null } = {}) =>
  renderToStaticMarkup(
    <WorkspaceCredentials
      conversationId="c1"
      attachedId={options.attachedId ?? null}
      lockbox={{ project_id: "research", entries, agent_accounts: options.agentAccounts ?? true }}
      getHeaders={() => ({})}
      act={async () => undefined}
      busy={null}
    />);

/** The labelled buttons drawn, leaving out the on/off switch (a button with no text of its own). */
const buttons = (html: string) =>
  [...html.matchAll(/<button(?![^>]*role="switch")[^>]*>(?:<[^>]+>)*([^<]*)/g)].map((m) => m[1]).filter(Boolean);

test("with the project's setting off the section says so and offers nothing", () => {
  const html = draw([github({ uses: [use("conversation:c1")] })], { agentAccounts: false });
  assert.match(html, /This project doesn&#x27;t let agents&#x27; own code use your accounts\./);
  assert.deepEqual(buttons(html), []);
  assert.doesNotMatch(html, /role="switch"/);
});

/** What the rows' info icons say, joined. */
const said = (html: string) => [...html.matchAll(/aria-label="([^"]*)"/g)].map((m) => m[1]).join(" | ")
  .replace(/&#x27;/g, "'");

test("the section is the chat's workspace's accounts, with what that means behind its info icon", () => {
  const html = draw([github()]);
  assert.match(html, /Accounts in this chat&#x27;s workspace/);
  assert.match(said(html), /It never sees your token/);
  // The default for all chats is set in the Lockbox: one line points there, and there is no switch here.
  assert.match(html, /Set a default for all your chats in your Lockbox\./);
  assert.doesNotMatch(html, /role="switch"/);
});

test("a connected entry that is not given offers a real Give access button", () => {
  const html = draw([github()]);
  assert.match(said(html), /gh and git to github\.com could act as you here\./);
  assert.deepEqual(buttons(html), ["Give access"]);
  assert.match(html, /ant-btn-primary[^>]*>(?:<[^>]+>)*Give access/);
});

test("a chat given access shows its level as a Read / Read and write choice, and Remove", () => {
  const read = draw([github({ uses: [use("conversation:c1")] })]);
  assert.match(said(read), /act as you, read only\./);
  assert.deepEqual(buttons(read), ["Read", "Read and write", "Remove"]);
  assert.match(read, /aria-pressed="true"[^>]*>(?:<[^>]+>)*Read</);
  const write = draw([github({ uses: [use("conversation:c1", true, "write")] })]);
  assert.match(said(write), /act as you, read and write\./);
  assert.deepEqual(buttons(write), ["Read", "Read and write", "Remove"]);
  assert.match(write, /aria-pressed="true"[^>]*>(?:<[^>]+>)*Read and write</);
});

test("a chat covered by the default for all chats says so, and offers both levels and Remove", () => {
  const html = draw([github({ uses: [use("conversations")] })]);
  assert.match(html, /from your default for all chats/);
  assert.match(said(html), /read only, as in all your chats in this project\. That use stays read only; read and write is given to this chat on its own\./);
  // Read and write here gives this chat its own use; the default stays read only.
  assert.deepEqual(buttons(html), ["Read", "Read and write", "Remove"]);
  // A use for all chats stored at write still reads as read only.
  const stored = draw([github({ uses: [use("conversations", true, "write")] })]);
  assert.doesNotMatch(said(stored), /read and write, as in all/);
  const off = draw([github({ uses: [use("conversations"), use("conversation:c1", false)] })]);
  assert.match(off, /Off in this chat/);
  assert.match(said(off), /on for all your chats and off in this one\./);
  assert.deepEqual(buttons(off), ["Give access"]);
});

test("an attached workspace's grant is its own, and the section says so", () => {
  const html = draw([github({ uses: [use("workspace:w9"), use("conversations")] })], { attachedId: "w9" });
  assert.match(html, /Accounts in this workspace/);
  assert.match(said(html), /holds in every chat that workspace is attached to/);
  assert.deepEqual(buttons(html), ["Read", "Read and write", "Remove"]);
  assert.doesNotMatch(html, /Set a default for all your chats/);
});

test("an organization that holds the service to read offers no read and write", () => {
  const held = { not_offered: false, read_only: true, not_for_agent_code: false, not_for_skills_bundles: false };
  const html = draw([github({ narrowed: held, uses: [use("conversation:c1")] })]);
  assert.match(html, /disabled=""[^>]*>(?:<[^>]+>)*Read and write</);
});

test("an entry that is missing or dead offers nothing but the way to the lockbox", () => {
  const missing = draw([github({ state: "needs_connection", uses: [use("conversation:c1")] })]);
  assert.match(missing, /Not connected: connect it in your Lockbox/);
  assert.match(said(missing), /GitHub is not connected\. Open your Lockbox to connect GitHub\./);
  assert.deepEqual(buttons(missing), []);
  const none = draw([github({ code_reaches: "" })]);
  assert.match(none, /Nothing in your lockbox can be used from a workspace yet\./);
});

test("no value, last four or account name is drawn", () => {
  const html = draw([github({ uses: [use("conversation:c1")] })]);
  assert.doesNotMatch(html, /4f2a|ada-lovelace/);
  assert.match(said(html), /gh and git to github\.com act as you, read only\./);
  assert.doesNotMatch(html, /`/);
});
