/**
 * Motet - Chat Explorer - Lockbox Card Render Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The thread card asks a plain question (or says what happened to an
 *     entry that stopped working), keeps the risk behind "What this
 *     allows", and draws one action for the state a tool call was
 *     answered with: Connect (a sign-in button, or a token field in the
 *     card itself), Allow, or Reconnect; no button for a call that runs as
 *     no person; and "connected" once a sign-in finished. The frames the
 *     runtime really sends (``authRequiredFrames.json`` in the shared
 *     package, written and held by a runtime test) draw the same: a token
 *     service's frame draws the token field and no sign-in button. A
 *     card the agent asked for its own code draws Give access, and one
 *     that raises that code draws Allow read and write, whose label wraps
 *     inside its button in a narrow column. A skills
 *     bundle's Allow says who it is, where it acts as the person and at
 *     which level, that the agent can run any command there, and that the
 *     scripts never see the value; with nothing known of the bundle yet it
 *     draws no button.
 *
 * Usage:
 *     npx tsx --test src/components/LockboxCard.test.tsx
 *
 * Notes:
 *     - Rendered with react-dom/server: what is drawn first, with no
 *       clicks and no requests.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";

import { CARD_CAUTIONS, WHAT_THIS_ALLOWS, type AuthRequired } from "@motet/client";
import { LockboxCard } from "./LockboxCard";

const TOKEN: AuthRequired = {
  service_id: "github", display_name: "GitHub", entry: "github", kind: "token", consumer: "mcp:github",
};

/** The ``auth_required`` frames the runtime sends, written by its own test. */
const FRAMES: Record<string, { auth_required: AuthRequired }> = JSON.parse(readFileSync(
  new URL("../../../../packages/motet-client/src/api/fixtures/authRequiredFrames.json", import.meta.url),
  "utf8")).cases;
const frame = (name: string): AuthRequired => FRAMES[name].auth_required;

const draw = (auth: AuthRequired, signedIn = false) =>
  renderToStaticMarkup(
    <LockboxCard auth={auth} signedIn={signedIn} darkMode={false} getHeaders={() => ({})} onSignIn={() => undefined} />);

/** The action buttons drawn, leaving out the "What this allows" and "or paste a token" links. */
const buttons = (html: string) => [...html.matchAll(/<button[^>]*>(?:<[^>]+>)*([^<]*)/g)].map((m) => m[1])
  .filter((label) => label !== WHAT_THIS_ALLOWS && label !== "or paste a token");
const apostrophes = (html: string) => html.replace(/&#x27;/g, "'").replace(/&quot;/g, '"');

test("a token service's card holds the token field, and its one button is Connect", () => {
  const html = draw({ ...TOKEN, state: "needs_connection",
                      message: "GitHub needs a token of your own to continue. Connect it from this prompt." });
  assert.match(html, /Connect your GitHub account\?/);
  assert.match(html, /This tool needs a GitHub token of your own to continue\./);
  assert.match(html, /type="password"/);
  assert.ok(buttons(html).includes("Connect"));
  assert.doesNotMatch(html, /motet lockbox/);
});

test("allow is one button and nothing to paste", () => {
  const html = draw({ ...TOKEN, state: "needs_consent" });
  assert.match(html, /Let this tool use your GitHub account\?/);
  assert.deepEqual(buttons(html), ["Allow"]);
  assert.doesNotMatch(html, /<input/);
});

test("a card the agent asked for its own code is Give access, or a token field, and never a sign-in", () => {
  const code: AuthRequired = { ...TOKEN, consumer: "conversation:c1" };
  const give = draw({ ...code, state: "needs_consent",
                      message: "GitHub is in your Lockbox. Give the agent's code in this chat access and it can then use `gh` and `git` to github.com as you." });
  assert.match(give, /use <code>gh<\/code> and <code>git<\/code> to github\.com/);
  assert.match(give, /Let this chat use your GitHub account\?/);
  // The risk is one click away, not on the card.
  assert.match(give, new RegExp(`>${WHAT_THIS_ALLOWS}<`));
  assert.ok(!apostrophes(give).includes(CARD_CAUTIONS.grant));
  assert.deepEqual(buttons(give), ["Give access"]);
  assert.doesNotMatch(give, /<input/);
  const paste = draw({ ...code, state: "needs_connection" });
  assert.match(paste, /Let this chat use your GitHub account\?/);
  assert.match(paste, /type="password"/);
  assert.ok(buttons(paste).includes("Connect"));
  assert.doesNotMatch(paste, /Sign in/);
});

test("a finished sign-in never says the agent's code was given the entry", () => {
  const html = draw({ service_id: "google_workspace", display_name: "Google Workspace", kind: "sign_in",
                      state: "needs_connection", consumer: "conversation:c1" }, true);
  assert.match(html, /Google Workspace is connected\. Retry your request\./);
  assert.doesNotMatch(html, /can now use/);
});

test("reconnect asks for a new token, or a new sign-in", () => {
  const token = draw({ ...TOKEN, state: "needs_reconnect", reason: "check_failed" });
  // What happened leads.
  assert.match(token, /Your GitHub account stopped working/);
  assert.match(token, /type="password"/);
  assert.ok(buttons(token).includes("Reconnect"));
  const signIn = draw({ service_id: "google_workspace", display_name: "Google Workspace", kind: "sign_in",
                        state: "needs_reconnect", reason: "refresh_refused" });
  assert.deepEqual(buttons(signIn), ["Reconnect Google Workspace"]);
  assert.doesNotMatch(signIn, /<input/);
});

test("a sign-in service's card is one Connect button, and says connected once the sign-in finished", () => {
  const auth = { service_id: "google_workspace", display_name: "Google Workspace",
                 authorization_endpoint: "/api/v1/oauth/google_workspace/initiate" };
  assert.deepEqual(buttons(draw(auth)), ["Connect Google Workspace"]);
  const done = draw(auth, true);
  assert.match(done, /Google Workspace is connected\. Retry your request\./);
  assert.deepEqual(buttons(done), []);
});

test("an organization's own sign-in's card is its Sign in button, drawn before the lockbox says whose it is", () => {
  const html = draw({ service_id: "org_acme_crm", display_name: "Acme CRM", entry: "org_acme_crm", kind: "sign_in",
                      consumer: "mcp:crm", state: "needs_connection",
                      authorization_endpoint: "/api/v1/oauth/org_acme_crm/initiate" });
  assert.equal(buttons(html).length, 1);
  assert.doesNotMatch(html, /Added by/);  // the line comes from the person's lockbox once it answers
});

test("a call that runs as no person gets the reason and no button", () => {
  const html = draw({ ...TOKEN, state: "not_a_person" });
  assert.match(html, /this call runs as no person/);
  assert.deepEqual(buttons(html), []);
});

test("the runtime's frame for a token service draws the token field and no sign-in button", () => {
  const html = draw(frame("token_needs_connection"));
  assert.match(html, /Connect your GitHub account\?/);
  assert.match(html, /type="password"/);
  assert.deepEqual(buttons(html).filter((label) => label), ["Connect"]);
  assert.doesNotMatch(html, /Connect GitHub<\/button>|Connect GitHub<\/span><\/button>/);
  const again = draw(frame("token_needs_reconnect"));
  assert.match(again, /type="password"/);
  assert.ok(buttons(again).includes("Reconnect"));
});

test("the runtime's frames for consent and a dead sign-in draw Allow and Reconnect", () => {
  assert.deepEqual(buttons(draw(frame("token_needs_consent"))), ["Allow"]);
  assert.deepEqual(buttons(draw(frame("sign_in_needs_consent"))), ["Allow"]);
  assert.deepEqual(buttons(draw(frame("sign_in_needs_reconnect"))), ["Reconnect Google Workspace"]);
  assert.deepEqual(buttons(draw(frame("sign_in_needs_connection"))), ["Connect Google Workspace"]);
  assert.deepEqual(buttons(draw(frame("no_person"))), []);
});

test("the runtime's frames for the agent's own code draw Give access, or the token field, with the tool's words", () => {
  const give = draw(frame("code_needs_consent"));
  assert.deepEqual(buttons(give), ["Give access"]);
  assert.match(give, /Let this chat use your GitHub account\?/);
  assert.match(give, /could then use <code>gh<\/code> and <code>git<\/code> to github\.com as you, read only/);
  assert.match(draw(frame("code_workspace_needs_consent")), /Let this workspace use your GitHub account\?/);
  const paste = draw(frame("code_needs_connection"));
  assert.match(paste, /type="password"/);
  assert.match(paste, /Paste a GitHub token of your own and the agent&#x27;s code in this chat can use/);
});

test("a card that raises the agent's code is one button for read and write, saying what that lets it do", () => {
  const html = draw(frame("code_raise_write"));
  assert.deepEqual(buttons(html), ["Allow read and write for this chat"]);
  assert.match(html, /Let this chat change things on GitHub as you\?/);
  assert.match(html, /push, merge, comment or delete as you/);
  // What an injected agent could do is behind "What this allows".
  assert.doesNotMatch(html, /fed hostile content/);
  assert.match(CARD_CAUTIONS.raise, /fed hostile content/);
  assert.doesNotMatch(html, /<input/);
  assert.match(draw(frame("code_raise_write_all_chats")), /Your other chats stay read only\./);
  assert.deepEqual(buttons(draw(frame("code_workspace_raise_write"))), ["Allow read and write for this workspace"]);
});

test("a card's buttons wrap, and a long label wraps inside its button, so no label is cut off", () => {
  const html = draw(frame("code_raise_write"));
  const [button] = [...html.matchAll(/<button[^>]*>(?:<[^>]+>)*([^<]*)/g)]
    .filter((m) => m[1] !== WHAT_THIS_ALLOWS).map((m) => m[0]);
  assert.ok(button, "the raise card draws its button");
  assert.match(button, /white-space:normal/);
  assert.match(button, /max-width:100%/);
  assert.match(button, /height:auto/);
  assert.match(html, /display:flex;flex-wrap:wrap/);
});

test("an answer that names no kind draws no button until the lockbox says what the service takes", () => {
  const html = draw({ service_id: "github", display_name: "GitHub",
                      message: "GitHub needs a token of your own to continue." });
  assert.deepEqual(buttons(html), []);
  assert.doesNotMatch(html, /<input/);
  assert.match(html, /Checking how GitHub is connected/);
});

test("a skills bundle's card says what allowing it means, and offers the declared level or read only", () => {
  const skills: AuthRequired = {
    ...TOKEN, state: "needs_consent", consumer: "bundle:gh-skills", bundle_type: "skills", publisher: "vendor",
    hosts: ["api.github.com", "github.com"], access: "write",
  };
  const html = draw(skills).replace(/&#x27;/g, "'");
  assert.match(html, /Let gh-skills use your GitHub account\?/);
  assert.match(html, /gh-skills, from vendor, would act as you at api\.github\.com and github\.com, read and write\./);
  // The two sentences every screen says of a skills bundle are behind "What this allows".
  assert.match(html, new RegExp(`>${WHAT_THIS_ALLOWS}<`));
  assert.ok(!html.includes(CARD_CAUTIONS.skills));
  assert.deepEqual(buttons(html), ["Allow gh-skills", "Allow read only"]);
  assert.doesNotMatch(html, /<input/);
  // A bundle that declares read has one button.
  assert.deepEqual(buttons(draw({ ...skills, access: "read" })), ["Allow gh-skills"]);
  // With nothing known of what the bundle asks, the card waits for the lockbox and offers no button.
  const unknown = draw({ ...skills, access: undefined, hosts: undefined, publisher: undefined });
  assert.match(unknown, /Checking what gh-skills asks for/);
  assert.deepEqual(buttons(unknown), []);
  // A tools bundle's card is as it was: one Allow, the platform's words.
  const tools = draw({ ...TOKEN, state: "needs_consent", consumer: "bundle:crm-tools", message: "crm-tools wants to use your GitHub entry." });
  assert.deepEqual(buttons(tools), ["Allow crm-tools"]);
  assert.match(tools, /Let crm-tools use your GitHub account\?/);
});

test("a schedule's card offers read only and read and write, with the schedule named in its message", () => {
  const html = draw({ ...TOKEN, state: "needs_consent", consumer: "schedule:sched-1",
                      message: 'Your schedule "PR digest" runs code that wants your GitHub account.' });
  assert.match(html, /Let this schedule use your GitHub account\?/);
  assert.match(html, /Your schedule &quot;PR digest&quot; runs code that wants your GitHub account\./);
  assert.deepEqual(buttons(html), ["Allow read only", "Allow read and write"]);
  assert.doesNotMatch(html, /<input/);
  // No entry yet: the token field, and no second button.
  const connect = draw({ ...TOKEN, state: "needs_connection", consumer: "schedule:sched-1" });
  assert.match(connect, /Connect your GitHub account for this schedule\?/);
  assert.match(connect, /type="password"/);
  assert.ok(!buttons(connect).includes("Allow read and write"));
});

test("the runtime's frame for a schedule that changed says so, and its buttons allow it again", () => {
  const changed = draw(frame("schedule_changed"));
  assert.match(changed, /This schedule changed\. Let it use your GitHub account again\?/);
  assert.match(changed, /Your schedule &quot;PR digest&quot; changed since you allowed it/);
  assert.match(changed, /with nobody watching/);
  assert.deepEqual(buttons(changed), ["Allow again, read only", "Allow again, read and write"]);
  assert.doesNotMatch(changed, /<input/);
  // The entry stopped working as well: a new token is asked for, under the same words about the schedule.
  const reconnect = draw(frame("schedule_changed_needs_reconnect"));
  assert.match(reconnect, /Your GitHub account stopped working/);
  assert.match(reconnect, /Your schedule &quot;PR digest&quot; changed since you allowed it\./);
  assert.match(reconnect, /type="password"/);
});

test("the runtime's frames for a schedule draw its two buttons, or the token field, with the tool's words", () => {
  const allow = draw(frame("schedule_needs_consent"));
  assert.match(allow, /Let this schedule use your GitHub account\?/);
  assert.match(allow, /Your schedule &quot;PR digest&quot; needs it: /);
  assert.match(allow, /with nobody watching/);
  assert.deepEqual(buttons(allow), ["Allow read only", "Allow read and write"]);
  const paste = draw(frame("schedule_needs_connection"));
  assert.match(paste, /Connect your GitHub account for this schedule\?/);
  assert.match(paste, /type="password"/);
});
