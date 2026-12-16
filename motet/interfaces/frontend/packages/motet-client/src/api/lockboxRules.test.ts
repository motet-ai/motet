/**
 * Motet Client - Lockbox Wording and Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What the lockbox screens say: how an entry was made, who it acts
 *     as, when a token expires, which projects it serves, what uses it in
 *     one project (on, off, waiting), and the thread card's one action
 *     for each state of a tool call that could not use the person's entry.
 *     The card is also planned from the frames the runtime really sends
 *     (``fixtures/authRequiredFrames.json``, which a runtime test writes
 *     and holds equal to what a turn streams): a token service's frame
 *     gives the token field, ``needs_consent`` Allow, ``needs_reconnect``
 *     Reconnect, and no frame of a token service gives a sign-in button.
 *     A skills bundle is listed with the level in force, waits for an
 *     Allow again when its version declares more than the person answered
 *     for, and its card says what allowing it means.
 *
 * Usage:
 *     npx tsx --test src/api/lockboxRules.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import type { LockboxEntry } from "./lockbox.ts";
import type { ScheduleAccount } from "./lockboxRules.ts";
import {
  LOCKBOX_ABOUT, LOCKBOX_INTRO, actsAs, cardBody, cardPlan, connectVerb, connectedWords, entryFacts, expiryWords, madeBy,
  consumerBundle, openLockboxWords, reconnectWords, replacedFacts, resolveCardKind, scopeWords, takesToken, usedBy,
  ALL_CHATS_CONSUMER, CARD_CAUTIONS, CREDENTIALS_SETTING_OFF, GRANT_WARNING, WRITE_WARNING, accessWords, chatConsumer,
  ACCESS_LEVEL_REASON, ALL_CHATS_READ_ONLY, RAISE_WARNING,
  consumerChat, consumerWorkspace, credentialsLine, isAgentCode, workspaceConsumer,
  isSkillsBundle, skillsAllow, skillsBundleNote, skillsFacts, skillsUnknownWords, skillsUse,
  consumerSchedule, scheduleNote, scheduleAccounts, scheduleConsumer, scheduleNarrowedLine, SCHEDULE_WRITE_WARNING, ALLOW_AT, levelChange,
  SCHEDULE_ALLOW_AGAIN, scheduleChangedLine, scheduleChangedNote, scheduleRefusedLine, SKILLS_ANY_COMMAND, SKILLS_NEVER_SEE,
  ADD_A_CONNECTION, lockboxList,
  appReach, signInBeside, signInFirst, signInOfferedLine,
  NARROWING_REASONS, isNarrowingReason, narrowedLine, narrowingRefusal, narrowingWords,
  ALLOW_AGAIN, addOptionLabel, addedByLine, serviceChangedNote, SERVICE_CHANGED_REASON, scheduleChangedWhy,
  scheduleServiceChangedLine, ALL_CHATS_ONE_CHAT, serviceChangedWords,
  usedBySummary,
  type AuthRequired,
} from "./lockboxRules.ts";

/** The ``auth_required`` frames the runtime sends, written by its own test. */
const FRAMES: Record<string, { auth_required: AuthRequired }> = JSON.parse(
  readFileSync(new URL("./fixtures/authRequiredFrames.json", import.meta.url), "utf8")).cases;
const frame = (name: string): AuthRequired => FRAMES[name].auth_required;

const NOW = Date.parse("2026-11-13T12:00:00Z");

const row = (extra: Partial<LockboxEntry>): LockboxEntry => ({
  entry: "github", title: "GitHub", description: "", kinds: ["token"], help: "",
  state: "connected", kind: "token", scope: "organization", account: "ada-lovelace", last4: "4f2a",
  reconnect_reason: "", uses: [], asked_by: [], ...extra,
});

test("the view says what the lockbox is and promises nothing it does not do", () => {
  assert.match(LOCKBOX_INTRO, /accounts and tokens agents use for you/);
  // The rest is behind the view's info icon.
  assert.match(LOCKBOX_ABOUT, /nobody gets its value back: not an agent, not an admin, not you/);
  assert.match(LOCKBOX_ABOUT, /serves all your projects unless you make it for one/);
  assert.doesNotMatch(`${LOCKBOX_INTRO} ${LOCKBOX_ABOUT}`, /password manager|zero.knowledge|end.to.end/i);
});

test("an entry says how it was made and who it acts as", () => {
  assert.equal(madeBy(row({})), "Token ending 4f2a");
  assert.equal(madeBy(row({ last4: "" })), "Token");
  assert.equal(madeBy(row({ kind: "sign_in", last4: "" })), "Signed in");
  assert.equal(madeBy(row({ kind: "" })), "");
  assert.equal(actsAs(row({})), "as ada-lovelace");
  assert.equal(actsAs(row({ account: "" })), "");
});

test("a token's expiry is counted in days and a sign-in's is not shown", () => {
  const at = (iso: string) => expiryWords({ kind: "token", expires_at: iso }, NOW);
  assert.equal(at("2026-11-25T12:00:00"), "expires in 12 days");
  assert.equal(at("2026-11-14T13:00:00"), "expires in 1 day");
  assert.equal(at("2026-11-13T23:00:00"), "expires today");
  assert.equal(at("2026-11-13T11:59:00"), "expired");
  assert.equal(at("2026-11-25T12:00:00Z"), "expires in 12 days");
  assert.equal(at("not a time"), "");
  assert.equal(expiryWords({ kind: "token", expires_at: null }, NOW), "");
  assert.equal(expiryWords({ kind: "sign_in", expires_at: "2026-11-13T12:30:00" }, NOW), "");
});

test("an entry's line names who, how, when and where", () => {
  assert.deepEqual(entryFacts(row({ expires_at: "2026-11-25T12:00:00" }), NOW),
    ["as ada-lovelace", "Token ending 4f2a", "expires in 12 days", "All my projects"]);
  assert.deepEqual(entryFacts(row({ kind: "sign_in", last4: "", account: "", scope: "project" }), NOW),
    ["Signed in", "Only this project"]);
  assert.equal(scopeWords({ scope: "" }), "");
  assert.deepEqual(
    replacedFacts({ state: "connected", kind: "token", account: "ada", last4: "9c1d", reconnect_reason: "" }, NOW),
    ["as ada", "Token ending 9c1d", "All my projects"]);
});

test("the main button is one verb for the state", () => {
  assert.equal(connectVerb(row({ state: "needs_connection" })), "Connect");
  assert.equal(connectVerb(row({ state: "needs_reconnect" })), "Reconnect");
  assert.equal(connectVerb(row({})), "Replace");
  assert.equal(takesToken(row({})), true);
  assert.equal(takesToken(row({ kinds: ["sign_in"] })), false);
  assert.equal(reconnectWords("check_failed"), "its provider no longer accepts it");
  assert.equal(reconnectWords("expired"), "it expired");
  assert.equal(reconnectWords("something new"), "it stopped working");
});

test("used by lists the servers that ask for the entry, in this project only", () => {
  const github = { consumer: "mcp:github", server_id: "github", title: "GitHub" };
  const enterprise = { consumer: "mcp:github_enterprise", server_id: "github_enterprise", title: "GitHub Enterprise" };
  const use = (consumer: string, project_id: string, on = true) => ({ consumer, project_id, allowed: true, on });
  const found = usedBy(row({
    asked_by: [github, enterprise],
    uses: [use("mcp:github", "research"), use("mcp:github_enterprise", "billing"), use("mcp:old_server", "research", false)],
  }), "research");
  assert.deepEqual(found, [
    { consumer: "mcp:github", title: "GitHub", group: "tools", status: "on" },
    // Allowed in another project is not allowed here: it waits for an Allow.
    { consumer: "mcp:github_enterprise", title: "GitHub Enterprise", group: "tools", status: "waiting" },
    // A use stored for a server that no longer asks is folded away, to be forgotten.
    { consumer: "mcp:old_server", title: "old_server", group: "gone", status: "off" },
  ]);
  assert.deepEqual(usedBy(row({ asked_by: [github], uses: [use("mcp:github", "research", false)] }), "research"),
    [{ consumer: "mcp:github", title: "GitHub", group: "tools", status: "off" }]);
  // Nothing uses an entry that is not there, and nothing is offered that does not ask.
  assert.deepEqual(usedBy(row({ state: "needs_connection", asked_by: [github] }), "research"), []);
  assert.deepEqual(usedBy(row({ asked_by: [] }), "research"), []);
});

test("a tools bundle that asks is listed with its publisher and where its code can send", () => {
  const github = { consumer: "mcp:github", server_id: "github", title: "GitHub" };
  const crm = { consumer: "bundle:crm-tools", title: "crm-tools", bundle_id: "crm-tools", publisher: "vendor",
                hosts: ["api.github.com"] };
  const offline = { consumer: "bundle:offline-tools", title: "offline-tools", bundle_id: "offline-tools", hosts: [] };
  const use = (consumer: string, on = true) => ({ consumer, project_id: "research", allowed: true, on });
  const found = usedBy(row({ title: "GitHub", asked_by: [github, crm, offline],
                             uses: [use("bundle:crm-tools"), use("bundle:gone-tools", false)] }), "research");
  assert.deepEqual(found, [
    { consumer: "mcp:github", title: "GitHub", group: "tools", status: "waiting" },
    { consumer: "bundle:crm-tools", title: "crm-tools", group: "tools", tag: "by vendor", status: "on",
      note: "Tools published by vendor. Its code can send it only to api.github.com. Switching it off stops its "
        + "next use; a value it already holds works until GitHub ends it." },
    { consumer: "bundle:offline-tools", title: "offline-tools", group: "tools", status: "waiting",
      note: "Its code reaches no network. Switching it off stops its next use; a value it already holds "
        + "works until GitHub ends it." },
    // A use of a bundle that no longer asks is folded away under the bundle's name, to be forgotten.
    { consumer: "bundle:gone-tools", title: "gone-tools", group: "gone", status: "off" },
  ]);
  assert.equal(consumerBundle("bundle:crm-tools"), "crm-tools");
  assert.equal(consumerBundle("mcp:github"), "");
});

test("the card for a bundle's consent names the bundle, and keeps the platform's words", () => {
  const asked = cardPlan({ service_id: "github", display_name: "GitHub", entry: "github", kind: "token",
    state: "needs_consent", consumer: "bundle:crm-tools",
    message: "crm-tools (published by vendor) wants to use your GitHub entry in this project. Its code can send it only to: api.github.com. Allow it to continue." });
  assert.equal(asked.action, "allow");
  assert.equal(asked.heading, "Let crm-tools use your GitHub account?");
  assert.equal(asked.button, "Allow crm-tools");
  assert.equal(asked.consumer, "bundle:crm-tools");
  assert.match(asked.message, /published by vendor.*only to: api\.github\.com/);
  // Connecting from the card allows the bundle in the same step: the plan keeps the bundle as the consumer.
  const connect = cardPlan({ service_id: "github", display_name: "GitHub", entry: "github", kind: "token",
    state: "needs_connection", consumer: "bundle:crm-tools" });
  assert.equal(connect.action, "connect");
  assert.equal(connect.consumer, "bundle:crm-tools");
});

test("the card offers one action for each state", () => {
  const token = { service_id: "github", display_name: "GitHub", entry: "github", kind: "token", consumer: "mcp:github" };
  const connect = cardPlan({ ...token, state: "needs_connection", message: "GitHub needs a token of your own to continue. Connect it from this prompt or in your lockbox, then try again." });
  assert.deepEqual([connect.action, connect.kind, connect.button, connect.heading],
    ["connect", "token", "Connect GitHub", "Connect your GitHub account?"]);
  assert.equal(connect.message, "This tool needs a GitHub token of your own to continue.");
  const allow = cardPlan({ ...token, state: "needs_consent" });
  assert.deepEqual([allow.action, allow.button, allow.consumer, allow.entry, allow.heading],
    ["allow", "Allow", "mcp:github", "github", "Let this tool use your GitHub account?"]);
  // What happened leads, and the one button fixes it.
  const again = cardPlan({ ...token, state: "needs_reconnect", reason: "check_failed" });
  assert.deepEqual([again.action, again.button, again.heading],
    ["reconnect", "Reconnect GitHub", "Your GitHub account stopped working"]);
  assert.equal(again.message, "Its provider no longer accepts it.");
  const nobody = cardPlan({ ...token, state: "not_a_person" });
  assert.deepEqual([nobody.action, nobody.button], ["none", ""]);
});

test("a sign-in server's card signs in, and an answer with no state is a connect", () => {
  const plan = cardPlan({ service_id: "google_workspace", display_name: "Google Workspace",
                          authorization_endpoint: "/api/v1/oauth/google_workspace/initiate" });
  assert.deepEqual([plan.action, plan.kind, plan.entry, plan.consumer, plan.signInEndpoint],
    ["connect", "sign_in", "google_workspace", "mcp:google_workspace", "/api/v1/oauth/google_workspace/initiate"]);
  // With no kind and no sign-in named, the kind is unknown until the lockbox is asked.
  assert.equal(cardPlan({ service_id: "linear" }).kind, "");
  assert.equal(cardPlan({}).title, "unknown");
});

test("the card says who it connected as", () => {
  const github = { service_id: "github", display_name: "GitHub", entry: "github", kind: "token" as const };
  assert.equal(connectedWords(cardPlan({ ...github, state: "needs_connection" }), "ada-lovelace"),
               "Connected as ada-lovelace. Retry your request.");
  assert.equal(connectedWords(cardPlan({ service_id: "linear", display_name: "Linear", state: "needs_reconnect" }), ""),
               "Linear is connected. Retry your request.");
  assert.equal(connectedWords(cardPlan({ ...github, state: "needs_consent" }), "ada-lovelace"),
               "GitHub is allowed in this project. Retry your request.");
});

test("a card the agent asked for its own code gives that code the entry, and says where", () => {
  const code = { service_id: "github", display_name: "GitHub", entry: "github", kind: "token" as const };
  const allow = cardPlan({ ...code, state: "needs_consent", consumer: "conversation:c1" });
  assert.deepEqual([allow.action, allow.heading, allow.button, allow.consumer],
                   ["allow", "Let this chat use your GitHub account?", "Give access", "conversation:c1"]);
  // The one action gives the code the entry read only, whatever level an earlier use had.
  assert.deepEqual([allow.givesCode, allow.allowAccess], [true, "read"]);
  // The message is the tool's; a frame with none gets one line of what it allows, and the risk is behind
  // "What this allows".
  assert.equal(allow.message, "The agent's code in this chat could then use it as you, read only.");
  assert.equal(allow.caution, CARD_CAUTIONS.grant);
  assert.match(allow.caution ?? "", /never sees your token/);
  assert.equal(cardBody(allow, undefined), "allow");
  const connect = cardPlan({ ...code, state: "needs_connection", consumer: "conversation:c1" });
  assert.deepEqual([connect.action, connect.heading], ["connect", "Let this chat use your GitHub account?"]);
  assert.equal(cardBody(connect, undefined), "token");
  // The tool's own words are the card's, when it sent some.
  assert.equal(cardPlan({ ...code, state: "needs_connection", consumer: "conversation:c1", message: "As the tool said." }).message,
               "As the tool said.");
  const attached = cardPlan({ ...code, state: "needs_reconnect", consumer: "workspace:w9" });
  assert.equal(attached.heading, "Your GitHub account stopped working");
  assert.equal(connectedWords(allow, "ada-lovelace"),
               "The agent's code in this chat can now use GitHub as you, read only. Ask it to try again.");
  assert.equal(connectedWords(cardPlan({ ...code, state: "needs_connection", consumer: "workspace:w9" }), "ada-lovelace"),
               "The agent's code in this workspace can now use GitHub as you, read only. Ask it to try again.");
  // A finished sign-in made the entry and gave the code nothing: the card does not say it did.
  const signIn = cardPlan({ service_id: "google_workspace", display_name: "Google Workspace", kind: "sign_in",
                            state: "needs_connection", consumer: "conversation:c1" });
  assert.equal(connectedWords(signIn, ""), "Google Workspace is connected. Retry your request.");
  // A tool's or a bundle's card keeps its words, and sends no level.
  const tool = cardPlan({ ...code, state: "needs_consent", consumer: "mcp:github" });
  assert.deepEqual([tool.button, tool.givesCode, tool.allowAccess], ["Allow", false, undefined]);
  assert.equal(connectedWords(cardPlan({ ...code, state: "needs_consent", consumer: "bundle:crm" }), ""),
               "GitHub is allowed in this project. Retry your request.");
});

test("a card that raises the agent's code to read and write writes that code's own use at write", () => {
  const code = { service_id: "github", display_name: "GitHub", entry: "github", kind: "token" as const };
  const raise = cardPlan({ ...code, state: "needs_consent", consumer: "conversation:c1", reason: ACCESS_LEVEL_REASON,
                           access: "write" });
  assert.deepEqual([raise.action, raise.heading, raise.button, raise.consumer, raise.allowAccess],
                   ["allow", "Let this chat change things on GitHub as you?",
                    "Allow read and write for this chat", "conversation:c1", "write"]);
  assert.equal(cardBody(raise, undefined), "allow");
  // With no words from the tool, the card still says what read and write lets the agent do as the person, and
  // keeps what an injected agent could do behind "What this allows".
  assert.match(raise.message, /push, merge, comment or delete/);
  assert.ok((raise.caution ?? "").startsWith(RAISE_WARNING));
  assert.match(raise.caution ?? "", /fed hostile content/);
  const workspace = cardPlan({ ...code, state: "needs_consent", consumer: "workspace:w9", reason: ACCESS_LEVEL_REASON,
                               access: "write" });
  assert.deepEqual([workspace.button, workspace.allowAccess], ["Allow read and write for this workspace", "write"]);
  assert.equal(connectedWords(raise, "", "write"),
               "The agent's code in this chat can now read and change things on GitHub as you. Ask it to try again.");
  // Only an answer that names both the reason and write raises: anything else gives read, as before.
  for (const partial of [{ reason: ACCESS_LEVEL_REASON }, { access: "write" }]) {
    const plan = cardPlan({ ...code, state: "needs_consent", consumer: "conversation:c1", ...partial });
    assert.deepEqual([plan.button, plan.allowAccess], ["Give access", "read"]);
  }
  // A server's or a bundle's card never raises the agent's code.
  const tool = cardPlan({ ...code, state: "needs_consent", consumer: "mcp:github", reason: ACCESS_LEVEL_REASON,
                          access: "write" });
  assert.deepEqual([tool.button, tool.allowAccess], ["Allow", undefined]);
});

test("the runtime's frames for raising the agent's code plan read and write for its own use", () => {
  for (const [name, consumer, button] of [
    ["code_raise_write", "conversation:c1", "Allow read and write for this chat"],
    ["code_raise_write_all_chats", "conversation:c1", "Allow read and write for this chat"],
    ["code_workspace_raise_write", "workspace:w9", "Allow read and write for this workspace"],
  ]) {
    const plan = cardPlan(frame(name));
    assert.deepEqual([plan.action, plan.consumer, plan.button, plan.allowAccess], ["allow", consumer, button, "write"], name);
    assert.match(plan.message, /push, merge, comment or delete as you/, name);
  }
  assert.match(cardPlan(frame("code_raise_write_all_chats")).message, /Your other chats stay read only/);
});

test("the runtime's frame for a token service plans the token field, never a sign-in", () => {
  for (const name of ["token_needs_connection", "token_needs_reconnect"]) {
    const plan = cardPlan(frame(name));
    assert.equal(plan.kind, "token", name);
    assert.equal(plan.signInEndpoint, "", name);
    // The token field is drawn at once: before the lockbox answers, and whatever it answers.
    assert.equal(cardBody(plan, undefined), "token", name);
    assert.equal(cardBody(plan, null), "token", name);
    assert.equal(cardBody(plan, ["sign_in"]), "token", name);
  }
  const connect = cardPlan(frame("token_needs_connection"));
  assert.deepEqual([connect.action, connect.entry, connect.consumer, connect.heading],
    ["connect", "github", "mcp:github", "Connect your GitHub account?"]);
  const again = cardPlan(frame("token_needs_reconnect"));
  assert.deepEqual([again.action, again.button], ["reconnect", "Reconnect GitHub"]);
});

test("the runtime's frames for consent and for a dead sign-in plan Allow and Reconnect", () => {
  for (const name of ["token_needs_consent", "sign_in_needs_consent"]) {
    const plan = cardPlan(frame(name));
    assert.equal(plan.action, "allow", name);
    assert.equal(cardBody(plan, undefined), "allow", name);
  }
  assert.equal(cardPlan(frame("token_needs_consent")).button, "Allow");
  const dead = cardPlan(frame("sign_in_needs_reconnect"));
  assert.deepEqual([dead.action, dead.kind, cardBody(dead, undefined), dead.signInEndpoint],
    ["reconnect", "sign_in", "sign_in", "/api/v1/oauth/google_workspace/initiate"]);
  const signIn = cardPlan(frame("sign_in_needs_connection"));
  assert.deepEqual([signIn.action, signIn.kind, cardBody(signIn, undefined)], ["connect", "sign_in", "sign_in"]);
  assert.equal(cardBody(cardPlan(frame("no_person")), undefined), "none");
});

test("every frame the runtime sends names its state, kind, entry and consumer", () => {
  for (const [name, { auth_required: sent }] of Object.entries(FRAMES)) {
    for (const field of ["service_id", "display_name", "message", "state", "kind", "entry", "consumer"] as const) {
      assert.ok(sent[field], `${name} has no ${field}`);
    }
  }
});

test("an answer that names no kind asks the lockbox, and a token service never gets a sign-in button", () => {
  // What a frame looked like with only the service's name on it.
  const bare = cardPlan({ service_id: "github", display_name: "GitHub",
                          message: "GitHub needs a token of your own to continue." });
  assert.deepEqual([bare.kind, bare.action], ["", "connect"]);
  assert.equal(cardBody(bare, undefined), "ask_lockbox");     // no button while the lockbox is asked
  assert.equal(cardBody(bare, ["token"]), "token");            // it takes a token: the token field
  assert.equal(cardBody(bare, ["token", "sign_in"]), "token"); // a service that takes a token is a token's
  assert.equal(cardBody(bare, ["sign_in"]), "sign_in");
  assert.equal(cardBody(bare, null), "open_lockbox");          // could not ask: no dead button
  assert.equal(cardBody(bare, []), "open_lockbox");
  assert.equal(resolveCardKind(bare, ["token"]), "token");
  assert.equal(openLockboxWords("GitHub", "connect"), "Open your Lockbox to connect GitHub.");
  assert.equal(openLockboxWords("GitHub", "reconnect"), "Open your Lockbox to reconnect GitHub.");
  // An answer that names where a sign-in starts is a sign-in's without asking.
  const signIn = cardPlan({ service_id: "linear", authorization_endpoint: "/api/v1/oauth/linear/initiate" });
  assert.deepEqual([signIn.kind, cardBody(signIn, undefined)], ["sign_in", "sign_in"]);
});


const codeUse = (consumer: string, on = true, access: "read" | "write" | "" = "read", project_id = "research") =>
  ({ consumer, project_id, allowed: true, on, access });

test("a use by the agent's own code is named for what it is, with its access level", () => {
  assert.equal(chatConsumer("c1"), "conversation:c1");
  assert.equal(workspaceConsumer("w9"), "workspace:w9");
  assert.equal(consumerChat("conversation:c1"), "c1");
  assert.equal(consumerWorkspace("workspace:w9"), "w9");
  assert.equal(consumerChat("mcp:github"), "");
  assert.ok(isAgentCode(ALL_CHATS_CONSUMER) && isAgentCode("conversation:c1") && isAgentCode("workspace:w9"));
  assert.ok(!isAgentCode("mcp:github") && !isAgentCode("bundle:crm"));
  assert.equal(accessWords("write"), "read and write");
  // A use that names no level, or one this screen does not know, is read only.
  assert.equal(accessWords(""), "read only");
  assert.equal(accessWords("admin"), "read only");

  const asked = [{ consumer: "mcp:github", server_id: "github", title: "GitHub" }];
  const long = "Run this exact command with the code shell tool and show me its full output, nothing else";
  const names = { chats: { c1: "Fix the build", c3: long }, workspaces: { w9: "site" } };
  const found = usedBy(row({
    asked_by: asked,
    uses: [
      codeUse("conversation:c1"), codeUse("conversation:c2", false, "write"), codeUse(ALL_CHATS_CONSUMER, true, "write"),
      codeUse("workspace:w9"), codeUse("conversation:c3"), codeUse("conversation:elsewhere", true, "read", "billing"),
    ],
  }), "research", names);
  const on = "The agent's code there acts as you, read only. Change its level in that chat's Workspace view.";
  const ws = { group: "workspaces", onAccess: "read" };
  assert.deepEqual(found, [
    { consumer: "mcp:github", title: "GitHub", group: "tools", status: "waiting" },
    { consumer: "conversation:c1", title: "Chat: Fix the build", ...ws, status: "on", note: on, level: "read" },
    // A chat taken out of the use for all chats is listed, so the exception can be seen and undone.
    { consumer: "conversation:c2", title: "A chat", ...ws, status: "off",
      note: "Off for this chat, which your default for all chats would give it." },
    // The use for all chats is read only whatever its record says, and the row says where one chat is raised.
    { consumer: "conversations", title: "All my chats in this project", ...ws, status: "on", note: ALL_CHATS_READ_ONLY,
      level: "read" },
    { consumer: "workspace:w9", title: "Workspace: site", ...ws, status: "on", note: on, level: "read" },
    // A chat's title can be its whole first message: it is cut to fit a row.
    { consumer: "conversation:c3", title: "Chat: Run this exact command with the code shell tool…", ...ws,
      status: "on", note: on, level: "read" },
  ]);
  // Switching one of them on from the list sends read: a chat that had read and write (c2) does not get it back
  // without being asked. A server's or a bundle's row sends no level.
  assert.ok(found.filter((r) => r.consumer !== "mcp:github").every((r) => r.onAccess === "read"));
  assert.equal(found[0].onAccess, undefined);
  // No raw id reaches the screen.
  assert.ok(found.every((r) => !/conversation:|workspace:/.test(r.title)));

  // With the use for all chats off, a use that is switched off says nothing and is not listed.
  const quiet = usedBy(row({
    asked_by: [],
    uses: [codeUse("conversation:c1", false), codeUse(ALL_CHATS_CONSUMER, false), codeUse("workspace:w9", false), codeUse("conversation:c3")],
  }), "research", names);
  assert.deepEqual(quiet.map((r) => r.consumer), ["conversation:c3"]);
});

test("a screen that cannot name a chat gets the agent's own code as one line with no switch", () => {
  const asked = [{ consumer: "mcp:github", server_id: "github", title: "GitHub" }];
  const uses = [
    codeUse("conversation:c1"), codeUse("conversation:c2"), codeUse("conversation:c3", false),
    codeUse(ALL_CHATS_CONSUMER), codeUse("workspace:w9"), codeUse("conversation:elsewhere", true, "read", "billing"),
  ];
  const found = usedBy(row({ asked_by: asked, uses }), "research");
  assert.deepEqual(found, [
    { consumer: "mcp:github", title: "GitHub", group: "tools", status: "waiting" },
    { consumer: "", title: "The agent's own code", status: "on", summary: true, group: "workspaces", count: 4,
      note: "In all your chats in this project, 2 chats, 1 of your workspaces. Change it in Chat Explorer, in a "
        + "chat's Workspace view or the Lockbox." },
  ]);
  // Nothing on, nothing said; and with names every use is its own row.
  assert.deepEqual(usedBy(row({ asked_by: [], uses: [codeUse("conversation:c1", false)] }), "research"), []);
  assert.ok(usedBy(row({ asked_by: asked, uses }), "research", {}).every((r) => !r.summary));
});

const github = (extra: Partial<LockboxEntry> = {}) => row({ code_reaches: "`gh` and `git` to github.com", ...extra });
const here = { projectId: "research", conversationId: "c1", attachedWorkspaceId: "", agentAccounts: true };

test("the workspace view offers nothing while the project's setting is off", () => {
  const off = credentialsLine([github({ uses: [codeUse("conversation:c1")] })], { ...here, agentAccounts: false });
  assert.deepEqual(off, { title: "Accounts in this chat's workspace", offered: false, scope: "chat", place: "this chat",
                          note: CREDENTIALS_SETTING_OFF, rows: [] });
});

test("the workspace view says what the chat's code may use, and lists only what a workspace can", () => {
  const none = credentialsLine([github(), row({ entry: "google_workspace", title: "Google Workspace" })], here);
  assert.equal(none.offered, true);
  // A service no workspace proxy can add is not offered.
  assert.deepEqual(none.rows.map((r) => [r.entry, r.status, r.access, r.consumer]), [
    ["github", "available", "read", "conversation:c1"]]);
  assert.equal(none.rows[0].line, "`gh` and `git` to github.com could act as you here.");

  const read = credentialsLine([github({ uses: [codeUse("conversation:c1")] })], here).rows[0];
  assert.deepEqual([read.status, read.access, read.allChats], ["granted", "read", false]);
  assert.equal(read.line, "`gh` and `git` to github.com act as you, read only.");
  const write = credentialsLine([github({ uses: [codeUse("conversation:c1", true, "write")] })], here).rows[0];
  assert.deepEqual([write.status, write.access], ["granted", "write"]);
  assert.match(write.line, /act as you, read and write\.$/);

  // Switched off, nothing is in force: the row is read, which is what giving access again starts at.
  const off = credentialsLine([github({ uses: [codeUse("conversation:c1", false, "write")] })], here).rows[0];
  assert.deepEqual([off.status, off.access], ["available", "read"]);
  // Another chat's use, and one in another project, say nothing about this chat.
  const other = credentialsLine([github({ uses: [codeUse("conversation:c2"), codeUse("conversation:c1", true, "read", "billing")] })], here);
  assert.equal(other.rows[0].status, "available");
});

test("the use for all chats covers a chat with none of its own, and a chat switched off stays off", () => {
  const every = codeUse(ALL_CHATS_CONSUMER, true, "write");
  const byDefault = credentialsLine([github({ uses: [every] })], here).rows[0];
  // The use for all chats is read only, even a record stored at write, and the row says where the level is raised.
  assert.deepEqual([byDefault.status, byDefault.access, byDefault.allChats], ["by_default", "read", true]);
  assert.match(byDefault.line, /read only, as in all your chats in this project\. That use stays read only; read and write is given to this chat on its own\.$/);
  const offHere = credentialsLine([github({ uses: [every, codeUse("conversation:c1", false)] })], here).rows[0];
  assert.deepEqual([offHere.status, offHere.allChats], ["off_here", true]);
  // The chat's own use decides when it has one: its level, not the default's.
  const own = credentialsLine([github({ uses: [every, codeUse("conversation:c1", true, "read")] })], here).rows[0];
  assert.deepEqual([own.status, own.access, own.allChats], ["granted", "read", true]);
  // A default that is switched off covers nothing.
  const defaultOff = credentialsLine([github({ uses: [codeUse(ALL_CHATS_CONSUMER, false)] })], here).rows[0];
  assert.deepEqual([defaultOff.status, defaultOff.allChats], ["available", false]);
});

test("an attached workspace has its own use, which the use for all chats never covers", () => {
  const attached = { ...here, attachedWorkspaceId: "w9" };
  const line = credentialsLine([github({ uses: [codeUse(ALL_CHATS_CONSUMER), codeUse("conversation:c1")] })], attached);
  assert.equal(line.scope, "workspace");
  assert.match(line.note, /holds in every chat that workspace is attached to/);
  assert.deepEqual([line.rows[0].status, line.rows[0].consumer, line.rows[0].allChats], ["available", "workspace:w9", false]);
  const granted = credentialsLine([github({ uses: [codeUse("workspace:w9", true, "write")] })], attached).rows[0];
  assert.deepEqual([granted.status, granted.access], ["granted", "write"]);
});

test("an entry that is missing or dead sends the person to the lockbox, whatever was given", () => {
  const uses = [codeUse("conversation:c1")];
  const missing = credentialsLine([github({ state: "needs_connection", uses })], here).rows[0];
  assert.equal(missing.status, "not_connected");
  assert.equal(missing.line, "GitHub is not connected. Open your Lockbox to connect GitHub.");
  assert.equal(missing.access, "read");
  const dead = credentialsLine([github({ state: "needs_reconnect", uses })], here).rows[0];
  assert.equal(dead.status, "needs_reconnect");
  assert.match(dead.line, /needs reconnecting/);
});

test("the warnings say what a grant and a write level let the agent do, in plain words", () => {
  assert.match(GRANT_WARNING, /act as you on this service from code it writes and runs/);
  assert.match(GRANT_WARNING, /opens to the internet/);
  assert.match(WRITE_WARNING, /change things as you, not only read them/);
  assert.doesNotMatch(GRANT_WARNING + WRITE_WARNING, /token is safe|cannot be misused/i);
});

const SKILLS = {
  consumer: "bundle:gh-skills", title: "gh-skills", bundle_id: "gh-skills", bundle_type: "skills" as const,
  access: "write" as const, publisher: "vendor", hosts: ["api.github.com", "uploads.github.com", "github.com"],
};
const skillsUseRow = (extra: object = {}) =>
  ({ consumer: "bundle:gh-skills", project_id: "research", allowed: true, on: true, ...extra });

test("a skills bundle's level in force is the lower of what it declares and what the person allowed", () => {
  const read = { ...SKILLS, access: "read" as const };
  // Never allowed here: it waits, and Allow would give the declared level.
  assert.deepEqual(skillsUse(SKILLS, undefined), { status: "waiting", level: "write", asksMore: false });
  assert.deepEqual(skillsUse(read, undefined), { status: "waiting", level: "read", asksMore: false });
  // Allowed at the declared level; held to read against a declared write (and not asked again).
  assert.deepEqual(skillsUse(SKILLS, skillsUseRow({ access: "write", asked: "write" })), { status: "on", level: "write", asksMore: false });
  assert.deepEqual(skillsUse(SKILLS, skillsUseRow({ access: "read", asked: "write" })), { status: "on", level: "read", asksMore: false });
  // The version moved to read: the lower level, nobody asked.
  assert.deepEqual(skillsUse(read, skillsUseRow({ access: "write", asked: "write" })), { status: "on", level: "read", asksMore: false });
  // The version moved from read to write, or the record names no level: the person is asked again.
  assert.deepEqual(skillsUse(SKILLS, skillsUseRow({ access: "read", asked: "read" })), { status: "waiting", level: "write", asksMore: true });
  assert.deepEqual(skillsUse(SKILLS, skillsUseRow()), { status: "waiting", level: "write", asksMore: true });
  // Switched off stays off, whatever the version asks.
  assert.equal(skillsUse(SKILLS, skillsUseRow({ on: false, access: "read", asked: "read" })).status, "off");
  // The server's level in force wins: held to read by the organization, and nothing for a version that declares
  // a level no screen knows (where the screen once read write).
  assert.deepEqual(skillsUse(SKILLS, skillsUseRow({ access: "write", asked: "write", in_force: "read" })),
    { status: "on", level: "read", asksMore: false });
  const unknown = { ...SKILLS, access: "admin" as unknown as "write" };
  assert.equal(skillsUse(unknown, skillsUseRow({ access: "write", asked: "write", in_force: "" })).status, "waiting");
  assert.equal(isSkillsBundle(SKILLS), true);
  assert.equal(isSkillsBundle({ bundle_type: "tools" }), false);
  assert.equal(isSkillsBundle(undefined), false);
});

test("used by lists a skills bundle with its level, what allowing it means, and its switch", () => {
  const crm = { consumer: "bundle:crm-tools", title: "crm-tools", bundle_id: "crm-tools", bundle_type: "tools" as const,
                publisher: "vendor", hosts: ["api.github.com"] };
  const note = (level: string, more = "") =>
    `Skills published by vendor. ${more}Its skills act as you at api.github.com, uploads.github.com and `
    + `github.com, ${level}. ${SKILLS_ANY_COMMAND} ${SKILLS_NEVER_SEE} Switching it off stops its next command.`;
  // Waiting: Allow gives the level the installed version declares.
  assert.deepEqual(usedBy(row({ title: "GitHub", asked_by: [SKILLS] }), "research"), [
    { consumer: "bundle:gh-skills", title: "gh-skills", group: "skills", tag: "by vendor", status: "waiting",
      note: note("read and write"), allowAccess: "write" },
  ]);
  // On at write: the person can hold it to read only. Held to read: they can give write back.
  const on = (access: string) => usedBy(row({ title: "GitHub", asked_by: [SKILLS, crm],
    uses: [skillsUseRow({ access, asked: "write" })] }), "research");
  const skills = { consumer: "bundle:gh-skills", title: "gh-skills", group: "skills", tag: "by vendor", status: "on" };
  assert.deepEqual(on("write")[0], { ...skills, level: "write",
    note: note("read and write"), levelChange: { label: "Make it read only", access: "read" } });
  assert.deepEqual(on("read")[0], { ...skills, level: "read",
    note: note("read only"), levelChange: { label: "Allow read and write", access: "write" } });
  // A tools bundle beside it reads as before: its code holds the value.
  assert.match(on("write")[1].note ?? "", /^Tools published by vendor\. Its code can send it only to api\.github\.com\./);
  assert.equal(on("write")[1].group, "tools");
  assert.equal(on("write")[1].levelChange, undefined);
  // A bundle that declares read has no level to choose.
  const readOnly = usedBy(row({ asked_by: [{ ...SKILLS, access: "read" }], uses: [skillsUseRow({ access: "read", asked: "read" })] }), "research");
  assert.equal(readOnly[0].levelChange, undefined);
  assert.match(readOnly[0].note ?? "", /github\.com, read only\./);
  // A version that now asks for more waits for an Allow again, and says so.
  const more = usedBy(row({ asked_by: [SKILLS], uses: [skillsUseRow({ access: "read", asked: "read" })] }), "research");
  assert.deepEqual(more, [{ consumer: "bundle:gh-skills", title: "gh-skills", group: "skills", tag: "by vendor",
    status: "waiting",
    note: note("read and write", "It now asks for read and write access. "), allowAccess: "write" }]);
  // Switched off: its switch, and no level button.
  const off = usedBy(row({ asked_by: [SKILLS], uses: [skillsUseRow({ on: false, access: "read", asked: "write" })] }), "research");
  assert.equal(off[0].status, "off");
  assert.equal(off[0].levelChange, undefined);
  assert.equal(skillsBundleNote({ bundle_type: "skills", hosts: [] }, "read"),
    "Its skills act as you, read only. The agent can run any command in that skill's workspace as "
    + "you, not only the skill's own scripts. Its scripts never see the value: the workspace's network adds it on "
    + "the way out. Switching it off stops its next command.");
});

test("the card for a skills bundle says who it is, where it acts as you, at which level, and what the agent can run", () => {
  const auth: AuthRequired = { service_id: "github", display_name: "GitHub", entry: "github", kind: "token",
    state: "needs_consent", consumer: "bundle:gh-skills", bundle_type: "skills" };
  const plan = cardPlan(auth);
  assert.equal(plan.skills, true);
  assert.equal(plan.action, "allow");
  // A tools bundle's card and a server's are not a skills bundle's.
  assert.equal(cardPlan({ ...auth, bundle_type: "tools" }).skills, false);
  assert.equal(cardPlan({ ...auth, bundle_type: undefined }).skills, false);
  assert.equal(cardPlan({ ...auth, consumer: "mcp:github" }).skills, false);
  const card = skillsAllow(plan, SKILLS);
  assert.deepEqual(card, {
    heading: "Let gh-skills use your GitHub account?",
    message: "gh-skills, from vendor, would act as you at api.github.com, uploads.github.com and github.com, "
      + "read and write.",
    // What the agent can run there, and that the scripts never see the value, is behind "What this allows".
    caution: `${SKILLS_ANY_COMMAND} ${SKILLS_NEVER_SEE}`,
    button: "Allow gh-skills", access: "write", readOnly: { button: "Allow read only", access: "read" },
  });
  // A bundle that declares read has one button, and it allows read.
  const read = skillsAllow(plan, { ...SKILLS, access: "read" });
  assert.equal(read.access, "read");
  assert.equal(read.readOnly, undefined);
  assert.match(read.message, /github\.com, read only\.$/);
  // One the person allowed before that now declares more says so.
  assert.match(skillsAllow(plan, SKILLS, true).message, /^gh-skills, from vendor, now asks to act as you.*more than you allowed/);
  assert.equal(skillsAllow(plan, { bundle_type: "skills", access: "write" }).message,
               "gh-skills would act as you, read and write.");
});

test("the card takes what a skills bundle asks from the lockbox, and from the frame only until it answers", () => {
  const auth: AuthRequired = { service_id: "github", entry: "github", state: "needs_consent", consumer: "bundle:gh-skills",
    bundle_type: "skills", publisher: "frame-vendor", hosts: ["github.com"], access: "read" };
  // Not answered yet: the frame's own facts.
  assert.deepEqual(skillsFacts(auth, "bundle:gh-skills", undefined),
    { bundle_type: "skills", access: "read", publisher: "frame-vendor", hosts: ["github.com"] });
  // The lockbox could not be asked: still the frame's. A frame that says nothing: unknown.
  assert.equal(skillsFacts(auth, "bundle:gh-skills", null)?.publisher, "frame-vendor");
  assert.equal(skillsFacts({ ...auth, access: undefined }, "bundle:gh-skills", undefined), undefined);
  // Answered: the lockbox's row wins, and a bundle it does not list as a skills asker is not allowed from the card.
  assert.equal(skillsFacts(auth, "bundle:gh-skills", [SKILLS])?.publisher, "vendor");
  assert.equal(skillsFacts(auth, "bundle:gh-skills", []), undefined);
  assert.equal(skillsFacts(auth, "bundle:gh-skills", [{ ...SKILLS, bundle_type: "tools" }]), undefined);
  const plan = cardPlan(auth);
  assert.equal(skillsUnknownWords(plan, false), "Checking what gh-skills asks for…");
  assert.equal(skillsUnknownWords(plan, true), "Open your Lockbox to allow gh-skills to use github.");
});

test("a schedule's card allows that schedule, read only or read and write, in the tool's words", () => {
  const auth: AuthRequired = {
    service_id: "github", display_name: "GitHub", entry: "github", kind: "token", state: "needs_consent",
    consumer: "schedule:sched-1", message: 'Your schedule "PR digest" runs code that wants your GitHub account.',
  };
  assert.equal(consumerSchedule("schedule:sched-1"), "sched-1");
  assert.equal(consumerSchedule("conversation:c1"), "");
  const plan = cardPlan(auth);
  assert.equal(plan.schedule, true);
  assert.equal(plan.givesCode, false);
  assert.equal(plan.action, "allow");
  assert.equal(plan.heading, "Let this schedule use your GitHub account?");
  assert.equal(plan.message, auth.message);
  // That nobody watches a run, and what read and write lets it do, is behind "What this allows".
  assert.equal(plan.caution, CARD_CAUTIONS.schedule);
  assert.match(plan.caution ?? "", /Nobody is watching a scheduled run/);
  // Two buttons: the first allows read only, the second read and write.
  assert.equal(plan.button, "Allow read only");
  assert.equal(plan.allowAccess, "read");
  assert.deepEqual(plan.alsoWrite, { button: "Allow read and write", access: "write" });
  assert.equal(connectedWords(plan, "", "read"), "This schedule's runs can now use GitHub as you, read only.");
  assert.equal(connectedWords(plan, "", "write"), "This schedule's runs can now use GitHub as you, read and write.");

  // No entry yet: the token field, whose save allows the schedule read only; a sign-in gives the schedule nothing.
  const connect = cardPlan({ ...auth, state: "needs_connection" });
  assert.equal(connect.heading, "Connect your GitHub account for this schedule?");
  assert.equal(connect.alsoWrite, undefined);
  assert.equal(cardBody(connect, undefined), "token");
  assert.equal(connectedWords(connect, "ada"), "This schedule's runs can now use GitHub as you, read only.");
  const signIn = cardPlan({ ...auth, kind: "sign_in", state: "needs_connection" });
  assert.equal(connectedWords(signIn, "ada@example.com"), "Connected as ada@example.com. Retry your request.");
  // A server's card and the agent's own code's are not a schedule's.
  assert.equal(cardPlan({ ...auth, consumer: "mcp:github" }).schedule, false);
  assert.equal(cardPlan({ ...auth, consumer: "conversation:c1" }).alsoWrite, undefined);
});

test("used by lists a schedule the person allowed, with its level, its switch and the other level", () => {
  const stored = (consumer: string, on: boolean, access: "read" | "write") =>
    ({ consumer, project_id: "research", allowed: true, on, since: 1, implied: false, access });
  const found = usedBy(row({ asked_by: [], uses: [stored("schedule:sched-1", true, "read")] }), "research",
    { schedules: { "sched-1": "PR digest" } });
  assert.deepEqual(found, [{
    consumer: "schedule:sched-1", title: "PR digest", group: "schedules", status: "on", level: "read",
    note: "Code in this schedule's runs acts as you, read only. Nobody is watching a scheduled run.",
    onAccess: "read", levelChange: { label: "Allow read and write", access: "write" },
  }]);
  assert.equal(scheduleNote("write"),
    "Code in this schedule's runs acts as you, read and write. Nobody is watching a scheduled run.");
  // The button for the other level is worded once, for a schedule's row, a skills bundle's and Automations.
  assert.deepEqual(levelChange("read"), { label: "Allow read and write", access: "write" });
  assert.deepEqual(levelChange(undefined), levelChange("read"));
  assert.deepEqual(levelChange("write"), { label: "Make it read only", access: "read" });
  assert.deepEqual(ALLOW_AT, { read: "Allow read only", write: "Allow read and write" });
  // One that may write can be held to read only; a screen that cannot name it still lists it.
  const [write] = usedBy(row({ asked_by: [], uses: [stored("schedule:sched-2", true, "write")] }), "research");
  assert.equal(write.title, "One of your schedules");
  assert.deepEqual(write.levelChange, { label: "Make it read only", access: "read" });
  // Switched off it keeps its switch and offers no level; another project's is not listed here.
  const [off] = usedBy(row({ asked_by: [], uses: [stored("schedule:sched-1", false, "write")] }), "research");
  // Switched on again from the row it is read only, whatever level it had.
  assert.deepEqual(off, { consumer: "schedule:sched-1", title: "One of your schedules", group: "schedules",
    status: "off", note: "Off for this schedule's runs.", onAccess: "read" });
  assert.deepEqual(usedBy(row({ asked_by: [], uses: [stored("schedule:sched-1", true, "read")] }), "default"), []);
});

test("a schedule allowed for something else than it runs now is never shown as allowed, on any screen", () => {
  const stored = (consumer: string, on: boolean, access: "read" | "write", stale: boolean) =>
    ({ consumer, project_id: "research", allowed: true, on, since: 1, implied: false, access, stale });
  const github = (uses: ReturnType<typeof stored>[]) =>
    row({ asked_by: [], code_reaches: "`gh` and `git` to github.com", uses });
  const changedNote = "What this schedule runs has changed since you allowed it, so its runs do not use your GitHub "
    + "account. Allow it again only if you want what it runs now to act as you.";
  assert.equal(scheduleChangedNote("GitHub"), changedNote);

  // The Lockbox's "Used by": the record says on, at read and write, and the row says neither. It waits for an
  // Allow that says the person approves what the schedule runs now, and that starts read only.
  for (const on of [true, false]) {
    const [used] = usedBy(github([stored("schedule:sched-1", on, "write", true)]), "research",
      { schedules: { "sched-1": "PR digest" } });
    assert.deepEqual(used, {
      consumer: "schedule:sched-1", title: "PR digest", group: "schedules", status: "waiting", note: changedNote,
      allowAccess: "read", allowLabel: "Allow again, read only", approveChanged: true,
    });
    // No switch to flip and no level button: nothing a click could take for an approval of the new target.
    assert.equal(used.levelChange, undefined);
    assert.equal(used.onAccess, undefined);
    assert.doesNotMatch(used.note ?? "", /acts as you, read/);
  }
  // One that has not changed is drawn as before, and says nothing of a change.
  const [fresh] = usedBy(github([stored("schedule:sched-1", true, "write", false)]), "research");
  assert.equal(fresh.status, "on");
  assert.equal(fresh.approveChanged, undefined);
  assert.equal(fresh.allowLabel, undefined);

  // The Automations row: the server marks the approval stale, and the row says the schedule changed, read only
  // until allowed again.
  assert.equal(scheduleChangedLine("`gh` to github.com"),
    "What this schedule runs has changed since you allowed it: `gh` to github.com act as nobody in its runs until "
    + "you allow it again.");
  assert.deepEqual(SCHEDULE_ALLOW_AGAIN, { read: "Allow again, read only", write: "Allow again, read and write" });

  // The thread's card: the reason the tool gives makes its buttons an approval of what the schedule runs now.
  const auth: AuthRequired = {
    service_id: "github", display_name: "GitHub", entry: "github", kind: "token", state: "needs_consent",
    consumer: "schedule:sched-1", reason: "schedule_changed",
    message: 'What your schedule "PR digest" runs has changed since you allowed it to use GitHub.',
  };
  const plan = cardPlan(auth);
  assert.equal(plan.approveChanged, true);
  assert.equal(plan.heading, "This schedule changed. Let it use your GitHub account again?");
  assert.equal(plan.message, auth.message);
  assert.equal(plan.button, "Allow again, read only");
  assert.equal(plan.allowAccess, "read");
  assert.deepEqual(plan.alsoWrite, { button: "Allow again, read and write", access: "write" });
  // A card with no message of its own still says why it asks.
  assert.equal(cardPlan({ ...auth, message: "" }).message, changedNote);
  // The entry stopped working too: the token saved from the card says it approves the changed schedule.
  const reconnect = cardPlan({ ...auth, state: "needs_reconnect" });
  assert.equal(reconnect.heading, "Your GitHub account stopped working");
  assert.equal(reconnect.approveChanged, true);
  // A schedule asked for the first time, and any other use with that reason, approve no change.
  assert.equal(cardPlan({ ...auth, reason: "" }).approveChanged, undefined);
  assert.equal(cardPlan({ ...auth, reason: "" }).button, "Allow read only");
  assert.equal(cardPlan({ ...auth, consumer: "conversation:c1" }).approveChanged, undefined);
  assert.equal(cardPlan({ ...auth, consumer: "mcp:github" }).approveChanged, undefined);
});

test("a schedule's row draws the accounts the server sent, each in words, and works none out itself", () => {
  const reaches = "`gh` and `git` to github.com";
  const account = (status: ScheduleAccount["status"], extra: Partial<ScheduleAccount> = {}): ScheduleAccount => ({
    entry: "github", title: "GitHub", reaches, status, approved: status === "allowed", access: "read",
    stale: status === "changed", refused_at: null, ...extra,
  });
  const rows = (...accounts: ScheduleAccount[]) => scheduleAccounts({ schedule_id: "sched-1", accounts });
  assert.equal(scheduleConsumer("sched-1"), "schedule:sched-1");

  // Allowed: the level in force.
  const [allowed] = rows(account("allowed", { access: "write" }));
  assert.deepEqual(allowed, {
    entry: "github", title: "GitHub", status: "allowed", access: "write", consumer: "schedule:sched-1", label: "",
    line: `${reaches} act as you in its runs, read and write.`, reason: "",
  });
  // At a glance each row says only what it needs: allowed shows its level; the rest say why they ask.
  assert.deepEqual(["off", "changed", "waiting", "not_allowed"].map((status) =>
    rows(account(status as ScheduleAccount["status"]))[0].label),
    ["Off: needs your OK", "Changed since you allowed it: needs your OK again", "Needs your OK",
     "Not allowed by your organization"]);
  assert.equal(rows(account("allowed"))[0].line, `${reaches} act as you in its runs, read only.`);
  // Switched off, changed, waiting and refused start read only, whatever level the server's row carries.
  for (const status of ["off", "changed", "waiting", "refused"] as const) {
    assert.equal(rows(account(status, { access: "write" }))[0].access, "read", status);
  }
  assert.equal(rows(account("off"))[0].line, "GitHub is off for this schedule's runs.");
  assert.equal(rows(account("changed"))[0].line, scheduleChangedLine(reaches));
  assert.equal(scheduleChangedWhy(rows(account("changed"))[0]), "What it runs has changed since you allowed it.");
  // Changed because the organization changed its service, not what the schedule runs: said so.
  const moved = rows(account("changed", { title: "Acme CRM", reason: SERVICE_CHANGED_REASON }))[0];
  assert.equal(moved.line, scheduleServiceChangedLine("Acme CRM", reaches));
  assert.equal(moved.line, `Your organization changed where Acme CRM is sent since you allowed this schedule: ${reaches} `
    + "act as nobody in its runs until you allow it again.");
  assert.equal(scheduleChangedWhy(moved), "Your organization changed where Acme CRM is sent since you allowed it.");
  assert.equal(moved.label, "Your organization changed it: needs your OK again");
  assert.equal(rows(account("waiting"))[0].line,
    `Its runs have no GitHub account: ${reaches} act as nobody there until you allow this schedule.`);

  // A refused run says when it ran, in the screen's words, and what allowing the schedule gives.
  const refused = scheduleAccounts(
    { schedule_id: "sched-1", accounts: [account("refused", { refused_at: "2026-11-20T09:00:00+00:00" })] },
    (iso) => `at ${iso.slice(11, 16)}`);
  assert.equal(refused[0].line, scheduleRefusedLine("GitHub", reaches, "at 09:00"));
  assert.equal(refused[0].label, "Refused a run at 09:00: needs your OK");
  assert.equal(scheduleRefusedLine("GitHub", reaches, "at 09:00"),
    `Its run at 09:00 could not use your GitHub account: ${reaches} act as nobody in its runs until you allow `
    + "this schedule.");
  // With no formatter of its own, the time is the browser's; with no time at all, "earlier".
  assert.match(rows(account("refused", { refused_at: "2026-11-20T09:00:00Z" }))[0].line, /^Its run on .+ could not use/);
  assert.match(rows(account("refused"))[0].line, /^Its run earlier could not use/);

  // A use the organization does not allow says so in its words, and that nothing allowed here changes it.
  const narrowed = rows(account("not_allowed", { title: "Google Workspace", reason: "organization_not_for_skills" }));
  assert.equal(narrowed[0].line, "Your organization doesn't let skills use Google Workspace. Its runs can't use your "
    + "Google Workspace account, whatever you allow here.");
  assert.equal(narrowed[0].line, scheduleNarrowedLine("organization_not_for_skills", "Google Workspace"));
  assert.equal(narrowed[0].access, "read");
  assert.equal(scheduleNarrowedLine("organization_services_unknown", "GitHub"),
    "Your organization's settings for GitHub can't be read just now. Try again in a minute.");
  assert.equal(scheduleNarrowedLine("", "GitHub"),
    "Your organization doesn't allow this use of GitHub. Its runs can't use your GitHub account, whatever you "
    + "allow here.");

  // Nothing sent, none sent, or a Lockbox the server could not read: no lines.
  assert.deepEqual(scheduleAccounts({ schedule_id: "sched-1" }), []);
  assert.deepEqual(scheduleAccounts({ schedule_id: "sched-1", accounts: null }), []);
  assert.deepEqual(rows(), []);
  assert.match(SCHEDULE_WRITE_WARNING, /Nobody is watching a scheduled run/);
});

test("a lockbox lists what the person has or something asks for, and offers the rest to add", () => {
  const service = (entry: string, title: string, extra: Partial<LockboxEntry> = {}): LockboxEntry => ({
    entry, title, description: "", kinds: ["token"], help: "", state: "needs_connection", kind: "",
    scope: "", account: "", last4: "", reconnect_reason: "", uses: [], asked_by: [], ...extra,
  });
  const rows = [
    service("github", "GitHub", { state: "connected", kind: "token", listed: true }),
    service("zendesk", "Zendesk", { listed: false }),
    service("linear", "Linear", { listed: true }),                // asked for, not connected yet
    service("asana", "Asana", { listed: false }),
    service("jira", "Jira"),                                      // an answer that does not say lists it
  ];
  const first = lockboxList(rows);
  assert.deepEqual(first.shown.map((row) => row.entry), ["github", "linear", "jira"]);
  assert.deepEqual(first.addable.map((row) => row.title), ["Asana", "Zendesk"]);   // by title
  // Picking one from "Add a connection" shows its block, in the list's own order, and takes it off the offer.
  const picked = lockboxList(rows, ["zendesk"]);
  assert.deepEqual(picked.shown.map((row) => row.entry), ["github", "zendesk", "linear", "jira"]);
  assert.deepEqual(picked.addable.map((row) => row.entry), ["asana"]);
  assert.deepEqual(lockboxList([]), { shown: [], addable: [] });
  assert.equal(ADD_A_CONNECTION, "Add a connection");
});

test("a skill that needs scopes offers Reconnect for the ones the sign-in offers, and says so of the rest", () => {
  const drive = "https://www.googleapis.com/auth/drive";
  const chat = "https://www.googleapis.com/auth/chat.spaces";

  // Missing and on the service's list: Reconnect asks for exactly that scope.
  const missing = frame("skill_needs_scopes");
  const plan = cardPlan(missing);
  assert.deepEqual([plan.action, plan.kind, plan.skills], ["reconnect", "sign_in", true]);
  assert.equal(cardBody(plan, undefined), "sign_in");
  assert.equal(plan.heading, "Google Workspace needs more access for gh-skills's skills");
  assert.equal(plan.button, "Reconnect Google Workspace");
  assert.deepEqual(new URL(plan.signInEndpoint, "https://motet.test").searchParams.getAll("add_scopes"), [drive]);
  assert.equal(new URL(plan.signInEndpoint, "https://motet.test").pathname, "/api/v1/oauth/google_workspace/initiate");
  assert.match(plan.message, /need https:\/\/www\.googleapis\.com\/auth\/drive from Google Workspace/);

  // Missing and not on the list: nothing to press, and the card says why.
  const absent = cardPlan(frame("skill_scopes_not_offered"));
  assert.deepEqual([absent.action, absent.button], ["none", ""]);
  assert.equal(cardBody(absent, undefined), "none");
  assert.equal(absent.heading, "Google Workspace does not offer what gh-skills's skills needs");
  assert.match(absent.message, /which the Google Workspace sign-in does not offer/);

  // A tools bundle's call: the same Reconnect, and the heading names the bundle, not a skill.
  const tools = cardPlan(frame("tools_needs_scopes"));
  assert.deepEqual([tools.action, tools.heading, tools.button],
    ["reconnect", "Google Workspace needs more access for mail-tools", "Reconnect Google Workspace"]);
  assert.match(tools.signInEndpoint, /add_scopes=https%3A%2F%2Fwww\.googleapis\.com%2Fauth%2Fdrive$/);
  assert.match(tools.message, /^mail-tools needs .* Reconnect to grant it; what the sign-in already allows is kept\.$/);
  const toolsAbsent = cardPlan(frame("tools_scopes_not_offered"));
  assert.deepEqual([toolsAbsent.action, toolsAbsent.button], ["none", ""]);
  assert.equal(toolsAbsent.heading, "Google Workspace does not offer what mail-tools needs");

  // Some of each: Reconnect asks only for the one on the list, and the card names the other.
  const both = frame("skill_scopes_part_offered");
  const mixed = cardPlan(both);
  assert.equal(mixed.action, "reconnect");
  assert.deepEqual(new URL(mixed.signInEndpoint, "https://motet.test").searchParams.getAll("add_scopes"), [drive]);
  assert.deepEqual([both.missing_scopes, both.scopes_not_offered], [[drive, chat], [chat]]);
  assert.match(mixed.message, /They also need https:\/\/www\.googleapis\.com\/auth\/chat\.spaces/);

  // An answer with no message of its own still says what is missing.
  assert.equal(cardPlan({ ...both, message: "" }).message,
    `Reconnect Google Workspace to grant ${drive}. The Google Workspace sign-in does not offer ${chat}.`);
  assert.equal(cardPlan({ ...frame("skill_scopes_not_offered"), message: "" }).message,
    `The Google Workspace sign-in does not offer ${chat}.`);
});

test("a skill's request draws the skills card from the runtime's own frame", () => {
  // Allow: the frame carries what allowing the bundle means, so the card can say it before the lockbox answers.
  const allow = frame("skill_needs_consent");
  const plan = cardPlan(allow);
  assert.equal(plan.action, "allow");
  assert.equal(plan.skills, true);
  assert.equal(plan.consumer, "bundle:gh-skills");
  const facts = skillsFacts(allow, plan.consumer, undefined);
  assert.deepEqual(facts, {
    bundle_type: "skills", access: "write", publisher: "acme",
    hosts: ["api.github.com", "uploads.github.com", "github.com"],
  });
  const card = skillsAllow(plan, facts!);
  assert.equal(card.heading, "Let gh-skills use your GitHub account?");
  assert.match(card.message, /^gh-skills, from acme, would act as you at /);
  assert.equal(card.button, "Allow gh-skills");
  assert.deepEqual(card.readOnly, { button: "Allow read only", access: "read" });
  // A bundle that now declares more than the person allowed asks again, in those words.
  const more = frame("skill_asks_more");
  assert.equal(more.reason, "bundle_asks_more");
  assert.match(skillsAllow(cardPlan(more), skillsFacts(more, "bundle:gh-skills", undefined)!, true).message,
    /now asks to act as you/);
  // No entry yet: a token field, whose save allows the bundle in the same step; the message is the tool's.
  const connect = cardPlan(frame("skill_needs_connection"));
  assert.equal(connect.action, "connect");
  assert.equal(connect.kind, "token");
  assert.equal(connect.skills, true);
  assert.equal(connect.consumer, "bundle:gh-skills");
  assert.equal(cardBody(connect, undefined), "token");
  assert.equal(connect.heading, "Connect your GitHub account for gh-skills?");
  assert.match(connect.message, /gh-skills's skills can use it as you, read and write/);
  assert.equal(connect.caution, CARD_CAUTIONS.skills);
  // Once the person acts, the card says what may now act as them and at which level, not a server's words.
  assert.equal(connectedWords(plan, "", "read"),
    "gh-skills's skills can now act as you at GitHub, read only. Ask the agent to try again.");
  assert.equal(connectedWords(plan, "", "write"),
    "gh-skills's skills can now act as you at GitHub, read and write. Ask the agent to try again.");
  assert.equal(connectedWords(connect, "ada-lovelace"),
    "gh-skills's skills can now act as you at GitHub. Ask the agent to try again.");
});


// ------------------------------------------------------------------ GitHub's sign-in (a GitHub App)

const REACH = "A sign-in reaches only the accounts and organizations where this platform's GitHub app is installed.";
const INSTALL = "https://github.com/apps/motet/installations/new";

test("a service that takes both kinds leads with its sign-in; one that takes one kind is as before", () => {
  assert.equal(signInFirst({ kinds: ["token", "sign_in"] }), true);
  assert.equal(signInFirst({ kinds: ["token"] }), false);  // the platform has no GitHub App: the token only
  assert.equal(signInFirst({ kinds: ["sign_in"] }), false);
});

test("a connected token of a service that also signs in says the sign-in is behind Replace", () => {
  const token = { kinds: ["token", "sign_in"] as ("token" | "sign_in")[], kind: "token" as const, state: "connected" as const,
    title: "GitHub" };
  assert.equal(signInOfferedLine(token), "You can sign in to GitHub in place of this token: Replace, then Sign in "
    + "to GitHub. A sign-in renews by itself.");
  assert.equal(signInOfferedLine({ ...token, kinds: ["token"] }), "");          // no app: the token only
  assert.equal(signInOfferedLine({ ...token, kind: "sign_in" }), "");           // already signed in
  assert.equal(signInOfferedLine({ ...token, state: "needs_connection" }), ""); // the connect form says it
});

test("the card offers a sign-in beside its token field only where the lockbox says the platform has one", () => {
  assert.equal(signInBeside("token", ["token", "sign_in"]), true);
  assert.equal(signInBeside("token", ["token"]), false);
  assert.equal(signInBeside("token", undefined), false);  // not known yet: the token field alone, never a guess
  assert.equal(signInBeside("token", null), false);
  assert.equal(signInBeside("allow", ["token", "sign_in"]), false);
});

test("an app's sign-in says where it reaches now, and how to reach more", () => {
  const signed = row({ kind: "sign_in", kinds: ["token", "sign_in"], sign_in_reach: REACH, install_url: INSTALL });
  const two = appReach({ ...signed, installations: [
    { account: "ada-lovelace", repositories: "all" }, { account: "acme-corp", repositories: "selected" }] });
  assert.equal(two.line, "Reaches ada-lovelace (all repositories) and acme-corp (selected repositories), where the "
    + "app is installed.");
  assert.equal(two.warn, false);
  assert.match(two.install, /another account or organization/);
  assert.match(two.install, /An organization's owners approve the install, or are asked to\./);
  const three = appReach({ ...signed, installations: [
    { account: "a", repositories: "" }, { account: "b", repositories: "all" }, { account: "c", repositories: "all" }] });
  assert.equal(three.line, "Reaches a, b (all repositories) and c (all repositories), where the app is installed.");
  // Installed nowhere the person can use: said as a warning, with the way out.
  const none = appReach({ ...signed, installations: [] });
  assert.equal(none.warn, true);
  assert.match(none.line, /reaches no repositories yet/);
  assert.ok(none.install);
  // GitHub did not answer: the template's sentence, never a guess at where it reaches.
  assert.deepEqual(appReach({ ...signed, installations: null }), { line: REACH, warn: false, install: two.install });
  // No install link from the platform: nothing points anywhere.
  assert.equal(appReach({ ...signed, install_url: "", installations: null }).install, "");
  // A token, or a service with no app, says nothing about an app.
  assert.deepEqual(appReach(row({ kinds: ["token"] })), { line: "", warn: false, install: "" });
  assert.equal(appReach({ ...signed, kind: "token", installations: [] }).line, REACH);
});


// ------------------------------------------------------------------ the organization's narrowing

const NARROWED = { not_offered: false, read_only: false, not_for_agent_code: false, not_for_skills_bundles: false };

test("a card for a use the organization does not allow says so and offers nothing", () => {
  for (const name of ["narrowed_code", "narrowed_skills", "narrowed_not_offered"]) {
    const auth = frame(name);
    assert.ok(isNarrowingReason(auth.reason));
    const plan = cardPlan(auth);
    assert.equal(plan.action, "none");
    assert.equal(plan.button, "");
    assert.equal(plan.heading, "Your organization doesn't allow this use of GitHub");
    assert.match(plan.message, /^Your organization/);
    assert.equal(cardBody(plan, ["token"]), "none");
  }
  assert.ok(!isNarrowingReason("project_setting_off") && !isNarrowingReason(undefined));
});

test("what the organization refuses, by kind of use", () => {
  assert.equal(narrowingRefusal(undefined, "code"), "");
  assert.equal(narrowingRefusal({ ...NARROWED, not_for_agent_code: true }, "code"), "organization_not_for_code");
  assert.equal(narrowingRefusal({ ...NARROWED, not_for_agent_code: true }, "skills"), "");
  assert.equal(narrowingRefusal({ ...NARROWED, not_for_skills_bundles: true }, "skills"), "organization_not_for_skills");
  assert.equal(narrowingRefusal({ ...NARROWED, not_offered: true }, "skills"), "organization_not_offered");
  assert.equal(narrowingRefusal({ ...NARROWED, read_only: true }, "code"), "");
  assert.equal(narrowingWords("organization_not_for_skills", "GitHub"), "Your organization doesn't let skills use GitHub.");
  assert.equal(narrowingWords("schedule_changed", "GitHub"), "");
});

test("a Lockbox row says in one line what the organization does not allow", () => {
  assert.equal(narrowedLine(row({})), "");
  assert.equal(narrowedLine(row({ narrowed: NARROWED })), "");
  assert.equal(narrowedLine(row({ narrowed: { ...NARROWED, read_only: true } })),
    "Your organization holds GitHub to read only.");
  assert.equal(narrowedLine(row({ narrowed: { ...NARROWED, not_for_agent_code: true, read_only: true } })),
    "Your organization doesn't let the agent's own code use GitHub and holds the rest to read only.");
  assert.equal(narrowedLine(row({ narrowed: { ...NARROWED, not_for_agent_code: true, not_for_skills_bundles: true } })),
    "Your organization doesn't let the agent's own code or skills use GitHub.");
  assert.match(narrowedLine(row({ narrowed: { ...NARROWED, not_offered: true } })),
    /^Your organization doesn't offer GitHub: only what it installed can use it/);
});

test("a use the organization refuses has no switch, and held to read offers no higher level", () => {
  const asked = [{ consumer: "mcp:github", server_id: "github", title: "GitHub" }, SKILLS];
  const uses: LockboxEntry["uses"] = [skillsUseRow({ access: "write", asked: "write" }), codeUse("conversation:c1"),
    { consumer: "schedule:s1", project_id: "research", allowed: true, on: true, access: "write" }];
  const names = { chats: { c1: "Release notes" }, schedules: { s1: "PR digest" } };
  const refused = usedBy(row({ asked_by: asked, uses, narrowed: { ...NARROWED, not_offered: true } }), "research", names);
  assert.deepEqual(refused.map((r) => [r.consumer, r.status]), [
    ["mcp:github", "waiting"], ["bundle:gh-skills", "not_allowed"], ["conversation:c1", "not_allowed"],
    ["schedule:s1", "not_allowed"]]);
  assert.equal(refused[1].note, "Your organization doesn't offer GitHub.");
  // Without names the agent's own code is not summed up as on.
  assert.ok(!usedBy(row({ asked_by: [], uses, narrowed: { ...NARROWED, not_for_agent_code: true } }), "research")
    .some((r) => r.summary));
  const held = usedBy(row({ asked_by: asked, uses, narrowed: { ...NARROWED, read_only: true } }), "research", names);
  assert.ok(held.every((r) => !r.levelChange));
  assert.ok(usedBy(row({ asked_by: asked, uses }), "research", names).some((r) => r.levelChange));
});

test("the workspace view says the organization does not allow it and offers nothing to give", () => {
  const line = credentialsLine([github({ uses: [codeUse("conversation:c1")], narrowed: { ...NARROWED, not_for_agent_code: true } })], here);
  assert.equal(line.rows[0].status, "not_allowed");
  assert.equal(line.rows[0].line, "Your organization doesn't let the agent's own code use GitHub.");
  const held = credentialsLine([github({ uses: [codeUse("conversation:c1")], narrowed: { ...NARROWED, read_only: true } })], here);
  assert.equal(held.rows[0].status, "granted");
  assert.equal(held.rows[0].heldToRead, true);
});

test("a card for a use waiting on the organization's settings says to try again and offers nothing", () => {
  const plan = cardPlan(frame("narrowed_unknown"));
  assert.equal(plan.action, "none");
  assert.equal(plan.button, "");
  assert.equal(plan.heading, "GitHub can't be used just now");
  assert.match(plan.message, /can't be read just now\. Try again in a minute/);
  assert.equal(narrowingWords("organization_services_unknown", "GitHub"),
    "Your organization's settings for GitHub can't be read just now. Try again in a minute.");
});

test("an organization's service names who added it, and a use from before it changed waits", () => {
  assert.equal(addedByLine({ added_by: "acme", sent_to: ["api.crm.example", "files.crm.example"] }),
    "Added by acme · sent to api.crm.example, files.crm.example");
  assert.equal(addedByLine({ added_by: "acme", sent_to: [] }), "Added by acme");
  assert.equal(addedByLine({}), "");
  // A sign-in the organization defined with its own client: where the person signs in, before they do.
  assert.equal(addedByLine({ added_by: "acme", signs_in_at: "login.crm.example", sent_to: ["api.crm.example"] }),
    "Added by acme · signs in at login.crm.example · sent to api.crm.example");
  // Where its codes and refresh tokens go is said too: the same host, or another one.
  assert.equal(addedByLine({ added_by: "acme", signs_in_at: "login.crm.example", tokens_at: "login.crm.example",
                             sent_to: ["api.crm.example"] }),
    "Added by acme · signs in and gets its tokens at login.crm.example · sent to api.crm.example");
  assert.equal(addedByLine({ added_by: "acme", signs_in_at: "login.crm.example", tokens_at: "auth.crm.example",
                             sent_to: ["api.crm.example"] }),
    "Added by acme · signs in at login.crm.example · tokens from auth.crm.example · sent to api.crm.example");
  assert.equal(addOptionLabel({ title: "Acme CRM", added_by: "acme" }), "Acme CRM (added by acme)");
  assert.equal(addOptionLabel({ title: "GitHub" }), "GitHub");
  assert.equal(reconnectWords("organization_changed_service"), "your organization changed where it signs in");
  const base = { state: "connected" as const, title: "Acme CRM" };
  const skills = { consumer: "bundle:crm-skills", title: "crm-skills", bundle_id: "crm-skills",
                   bundle_type: "skills" as const, access: "write" as const };
  const changed = usedBy({
    ...base, asked_by: [{ consumer: "mcp:crm", server_id: "crm", title: "CRM" }, skills],
    uses: [{ consumer: "mcp:crm", project_id: "p", allowed: true, on: true, service_changed: true },
           { consumer: "bundle:crm-skills", project_id: "p", allowed: true, on: true, access: "write",
             asked: "write", service_changed: true },
           { consumer: "conversation:c1", project_id: "p", allowed: true, on: true, access: "read",
             service_changed: true },
           { consumer: "schedule:s1", project_id: "p", allowed: true, on: true, access: "read", service_changed: true }],
  }, "p", { chats: { c1: "Fix it" } });
  assert.deepEqual(changed.map((r) => [r.consumer, r.status, r.allowLabel, r.allowAccess]), [
    ["mcp:crm", "waiting", ALLOW_AGAIN, undefined],
    ["bundle:crm-skills", "waiting", ALLOW_AGAIN, "write"],
    ["conversation:c1", "waiting", ALLOW_AGAIN, "read"],
    ["schedule:s1", "waiting", ALLOW_AGAIN, "read"],
  ]);
  assert.ok(changed.every((r) => r.note === serviceChangedNote("Acme CRM")));
  // Allow again is the answer that allows it for the service as it is now; a switch is never offered for it.
  assert.ok(changed.every((r) => r.approveChanged === true));
  // A chat switched off under "all my chats" waits for Allow again too: switching it on is not an answer.
  const offChat = usedBy({
    ...base, asked_by: [],
    uses: [{ consumer: "conversations", project_id: "p", allowed: true, on: true, access: "read", service_changed: true },
           { consumer: "conversation:c1", project_id: "p", allowed: true, on: false, access: "read",
             service_changed: true }],
  }, "p", { chats: { c1: "Fix it" } });
  assert.deepEqual(offChat.map((r) => [r.consumer, r.status, r.approveChanged]),
    [["conversations", "waiting", true], ["conversation:c1", "waiting", true]]);
  // The thread card's answer for a use the organization's change left waiting allows it again.
  const card = cardPlan({ service_id: "org_crm", display_name: "Acme CRM", state: "needs_consent",
                          reason: SERVICE_CHANGED_REASON, consumer: "mcp:crm" });
  assert.equal(card.action, "allow");
  assert.equal(card.approveChanged, true);
  assert.equal(cardPlan({ service_id: "org_crm", display_name: "Acme CRM", state: "needs_consent",
                          consumer: "mcp:crm" }).approveChanged, undefined);
  // A token saved for a service since removed and made again: the Reconnect saves a new one with its use, which
  // is the answer for the service as it is now (no 409 after the token is saved).
  const reconnect = cardPlan({ service_id: "org_crm", display_name: "Acme CRM", state: "needs_reconnect", kind: "token",
                               reason: SERVICE_CHANGED_REASON, consumer: "mcp:crm" });
  assert.equal(reconnect.action, "reconnect");
  assert.equal(reconnect.approveChanged, true);
  // Narrowing comes first: a skills use the organization does not allow is said so, whatever changed.
  const narrowed = usedBy({ ...base, narrowed: { not_offered: false, read_only: false, not_for_agent_code: false,
                                                  not_for_skills_bundles: true },
    asked_by: [skills], uses: [{ consumer: "bundle:crm-skills", project_id: "p", allowed: true, on: true,
                                 service_changed: true }] }, "p");
  assert.equal(narrowed[0].status, "not_allowed");
});


/** The server's rules and words (written by tests/unit/core/security/test_lockbox_rules_fixture.py). */
const RULES = JSON.parse(readFileSync(new URL("./fixtures/lockboxRules.json", import.meta.url), "utf8"));

test("the Lockbox's narrowing, its words and the changed-service words are the server's", () => {
  for (const [reason, words] of Object.entries(RULES.narrowing_words as Record<string, string>)) {
    assert.equal(narrowingWords(reason, "GitHub"), `${words.replace("{name}", "GitHub")}.`, reason);
    assert.ok(NARROWING_REASONS.includes(reason), reason);
  }
  for (const found of RULES.narrowing_refusals as Array<Record<string, any>>) {
    const n = { not_offered: false, read_only: false, not_for_agent_code: false, not_for_skills_bundles: false,
                ...found.narrowing };
    assert.equal(narrowingRefusal(n, "code"), found.code, JSON.stringify(found.narrowing));
    assert.equal(narrowingRefusal(n, "skills"), found.skills, JSON.stringify(found.narrowing));
  }
  assert.equal(serviceChangedWords("Acme CRM"), RULES.service_changed_words.replace("{name}", "Acme CRM"));
  assert.equal(SERVICE_CHANGED_REASON, RULES.service_changed_reason);
  assert.equal(ALL_CHATS_ONE_CHAT, RULES.all_chats_one_chat_words);
  assert.ok(ALL_CHATS_READ_ONLY.endsWith(RULES.all_chats_one_chat_words));
});

test("a token the organization's change left dead says so in a token's words", () => {
  assert.equal(reconnectWords(SERVICE_CHANGED_REASON), "your organization changed where it signs in");
  assert.equal(reconnectWords(SERVICE_CHANGED_REASON, "sign_in"), "your organization changed where it signs in");
  assert.equal(reconnectWords(SERVICE_CHANGED_REASON, "token"),
    "your organization removed this service and added it again");
  assert.equal(reconnectWords("expired", "token"), "it expired");
});

test("an account's summary counts every use its opened list shows, so the two agree", () => {
  const github = { consumer: "mcp:github", server_id: "github", title: "GitHub" };
  const demo = { consumer: "bundle:lockbox-demo", title: "lockbox-demo", bundle_id: "lockbox-demo", bundle_type: "tools" as const };
  const use = (consumer: string, on = true) => ({ consumer, project_id: "research", allowed: true, on });
  const rows = usedBy(row({ code_reaches: "`gh` to github.com", asked_by: [github, demo],
    uses: [use("mcp:github"), use("bundle:lockbox-demo", false), use("conversation:c1"), use("mcp:gone")] }),
    "research", { chats: { c1: "Fix the build" } }, { offerAllChats: true });
  // GitHub on and lockbox-demo off are both listed under Tools: two tools. The all-chats default offered while
  // off is not a use, and what is no longer installed is folded away.
  assert.deepEqual(usedBySummary(rows), { line: "Used by 2 tools, 1 workspace", waiting: 0 });
  assert.deepEqual(usedBySummary(usedBy(row({ asked_by: [github] }), "research")),
                   { line: "Used by 1 tool", waiting: 1 });
  assert.deepEqual(usedBySummary([]), { line: "Not used yet", waiting: 0 });
});
