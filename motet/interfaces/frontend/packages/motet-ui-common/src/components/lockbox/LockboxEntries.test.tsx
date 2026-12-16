/**
 * Motet UI Common - Lockbox Entries Render Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     What the lockbox list and the token field draw, rendered to markup:
 *     an account's summary line (who, how, "Used by 1 tool") and its one
 *     verb, what its info icon says, the two rows when a project's own
 *     entry is used in place of the one for all projects, its uses grouped
 *     as Tools, Skills, Workspaces and Schedules with a switch or Allow, a
 *     skills bundle's row with its level and the button that changes it,
 *     uses of what is no longer installed folded behind Forget, the
 *     default for all chats offered with a switch, a token field that is
 *     a password field holding nothing, and the tools that act as the
 *     organization.
 *
 * Usage:
 *     npx tsx --test src/components/lockbox/LockboxEntries.test.tsx
 *
 * Notes:
 *     - Rendered with react-dom/server: what is drawn first, with no
 *       clicks, every account opened (``expanded``) unless a test checks
 *       the summary alone. An info icon's text is its accessible name
 *       (``aria-label``), which the markup holds. What a click does is in
 *       the client's and the rules' tests.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { type LockboxEntry, SKILLS_ANY_COMMAND, SKILLS_NEVER_SEE } from "@motet/client";
import { LockboxEntries } from "./LockboxEntries";
import { TokenField } from "./TokenField";

const row = (extra: Partial<LockboxEntry>): LockboxEntry => ({
  entry: "github", title: "GitHub", description: "", kinds: ["token"], help: "Create a token.",
  state: "connected", kind: "token", scope: "organization", account: "ada-lovelace", last4: "4f2a",
  reconnect_reason: "", uses: [], asked_by: [], ...extra,
});

const draw = (entries: LockboxEntry[], extra: { showRefresh?: boolean; expanded?: boolean; offerAllChats?: boolean } = {}) =>
  renderToStaticMarkup(
    <LockboxEntries entries={entries} projectId="research" getHeaders={() => ({})} onChanged={() => undefined}
      expanded {...extra} />)
    .replace(/&#x27;/g, "'").replace(/&quot;/g, '"');

/** What the account's info icon says. */
const info = (html: string) => [...html.matchAll(/class="[^"]*lockbox-info[^"]*"[^>]*aria-label="([^"]*)"|aria-label="([^"]*)"[^>]*class="[^"]*lockbox-info/g)]
  .map((m) => m[1] ?? m[2]);

test("a connected GitHub token says signing in is there, behind Replace", () => {
  const html = draw([row({ kinds: ["token", "sign_in"] })]);
  assert.ok(info(html).some((text) => text.includes(
    "You can sign in to GitHub in place of this token: Replace, then Sign in to GitHub.")));
  assert.doesNotMatch(draw([row({})]), /You can sign in/);
});

test("an entry shows who it acts as, how it was made, and Replace and Disconnect", () => {
  const html = draw([row({
    asked_by: [{ consumer: "mcp:github", server_id: "github", title: "GitHub server" },
               { consumer: "mcp:ghe", server_id: "ghe", title: "GitHub Enterprise" }],
    uses: [{ consumer: "mcp:github", project_id: "research", allowed: true, on: true }],
  })]);
  // At a glance: who, how, what uses it, and how many wait for the person's OK.
  // The count is what the opened account lists, on or waiting alike.
  assert.match(html, /as ada-lovelace · Token ending 4f2a · Used by 2 tools/);
  assert.match(html, /1 asks for your OK/);
  assert.ok(info(html).some((text) => text.includes("All my projects")));
  assert.match(html, />connected</);
  assert.match(html, />Replace</);
  assert.match(html, />Disconnect</);
  // Used by: a switch for the one allowed here, Allow for the one waiting, and no field to type a name.
  assert.match(html, />Tools</);
  assert.match(html, /role="switch"[^>]*aria-checked="true"|aria-checked="true"[^>]*role="switch"/);
  assert.match(html, />Allow</);
  assert.doesNotMatch(html, /<input/);
});

test("a screen with no names shows the agent's own code as one line with no switch; one with names lists each", () => {
  const uses = [
    { consumer: "conversation:c1", project_id: "research", allowed: true, on: true, access: "write" as const },
    { consumer: "workspace:w9", project_id: "research", allowed: true, on: true, access: "read" as const },
  ];
  const summed = draw([row({ uses })]);
  assert.match(summed, /The agent's own code/);
  assert.match(summed, /Used by 2 workspaces/);
  assert.match(summed, /In 1 chat, 1 of your workspaces\. Change it in Chat Explorer/);
  assert.doesNotMatch(summed, /role="switch"/);
  assert.doesNotMatch(summed, /A chat|One of your workspaces/);
  const named = renderToStaticMarkup(
    <LockboxEntries entries={[row({ uses })]} projectId="research" getHeaders={() => ({})} onChanged={() => undefined}
      expanded useNames={{ chats: { c1: "Fix the build" }, workspaces: { w9: "site" } }} />).replace(/&#x27;/g, "'");
  assert.match(named, /Chat: Fix the build/);
  assert.match(named, /read and write/);
  assert.match(named, /Workspace: site/);
  assert.equal(named.match(/role="switch"/g)?.length, 2);
});

test("no entry offers Connect, and a dead one Reconnect with why", () => {
  const none = draw([row({ state: "needs_connection", kind: "", scope: "", account: "", last4: "",
                           description: "Your repositories" })]);
  assert.match(none, />Connect</);
  assert.match(none, />not connected</);
  assert.ok(info(none).includes("Your repositories"));
  assert.doesNotMatch(none, /Disconnect|Used by/);
  const dead = draw([row({ state: "needs_reconnect", reconnect_reason: "check_failed" })]);
  assert.match(dead, />Reconnect</);
  assert.match(dead, /Needs reconnecting: its provider no longer accepts it\./);
});

test("a project's own entry and the one it is used in place of each say so", () => {
  const html = draw([row({
    scope: "project", project_id: "research", account: "ada-at-work", last4: "9c1d",
    replaces: { state: "connected", kind: "token", account: "ada-lovelace", last4: "4f2a", reconnect_reason: "" },
  })]);
  assert.match(html, /as ada-at-work · Token ending 9c1d/);
  assert.ok(info(html).some((text) => text.includes("Only this project")
    && text.includes("This project uses it in place of your entry for all your projects.")));
  assert.match(html, /Your GitHub entry for all your projects/);
  assert.match(html, /as ada-lovelace · Token ending 4f2a · All my projects/);
  assert.ok(info(html).includes("Not used in this project: this project's own entry is used in its place."));
  assert.equal(html.match(/>Disconnect</g)?.length, 2);
});

test("a sign-in shows no token facts, and Refresh only where asked for", () => {
  const signIn = row({ entry: "linear", title: "Linear", kinds: ["sign_in"], kind: "sign_in", last4: "",
                       account: "ada@example.com", scope: "project", added_by: "acme",
                       expires_at: "2026-11-13T12:30:00" });
  const plain = draw([signIn]);
  assert.match(plain, /as ada@example.com · Signed in/);
  assert.match(plain, />from acme</);
  // A remote server's sign-in sends nothing from a workspace.
  assert.ok(info(plain).some((text) => text.includes("Only this project") && text.includes("Added by acme")));
  assert.doesNotMatch(plain, /expires|Refresh/);
  assert.match(draw([signIn], { showRefresh: true }), />Refresh</);
});

test("the token field is an empty password field with the service's help and its links", () => {
  const html = renderToStaticMarkup(
    <TokenField title="GitHub" help="Create one at https://github.com/settings/tokens (classic)."
      onSave={() => undefined} saveLabel="Connect" />);
  assert.match(html, /type="password"/);
  assert.match(html, /autoComplete="off"|autocomplete="off"/);
  assert.match(html, /value=""/);
  assert.match(html, /<a href="https:\/\/github.com\/settings\/tokens" target="_blank" rel="noopener noreferrer">/);
  assert.match(html, />Connect</);
  assert.match(html, /never shown again/);
});

test("a skills bundle is listed with its level, what allowing it means, a switch and the button that holds it to read", () => {
  const skills = { consumer: "bundle:gh-skills", title: "gh-skills", bundle_id: "gh-skills", bundle_type: "skills" as const,
                   access: "write" as const, publisher: "vendor", hosts: ["api.github.com", "github.com"] };
  const on = draw([row({ asked_by: [skills],
    uses: [{ consumer: "bundle:gh-skills", project_id: "research", allowed: true, on: true, access: "write", asked: "write" }] })]);
  assert.match(on, />gh-skills</);
  assert.match(on, />Skills</);
  assert.match(on, />by vendor</);
  assert.match(on, />read and write</);
  const said = info(on).find((text) => text.startsWith("Skills published by vendor")) ?? "";
  assert.match(said, /Its skills act as you at api\.github\.com and github\.com, read and write\./);
  // The two sentences every screen says of a skills bundle, as the rules word them.
  assert.ok(said.includes(SKILLS_ANY_COMMAND));
  assert.ok(said.includes(SKILLS_NEVER_SEE));
  assert.match(on, />Make it read only</);
  assert.match(on, /aria-checked="true"/);
  // Waiting for the person: Allow, and no level button until it is allowed.
  const waiting = draw([row({ asked_by: [skills], uses: [] })]);
  assert.match(waiting, />Allow</);
  assert.doesNotMatch(waiting, /Make it read only|role="switch"/);
  // One the person allowed for read that now asks for write waits again, and says so.
  const more = draw([row({ asked_by: [skills],
    uses: [{ consumer: "bundle:gh-skills", project_id: "research", allowed: true, on: true, access: "read", asked: "read" }] })]);
  assert.ok(info(more).some((text) => text.includes("It now asks for read and write access.")));
  assert.match(more, />Allow</);
});

test("a schedule allowed for something else than it runs now has no switch, and one button that allows it again", () => {
  const schedule = (stale: boolean) => draw([row({
    asked_by: [],
    uses: [{ consumer: "schedule:sched-1", project_id: "research", allowed: true, on: true, access: "write", stale }],
  })]);
  const changed = schedule(true);
  assert.match(changed, /One of your schedules/);
  assert.match(changed, />Schedules</);
  assert.ok(info(changed).some((text) => text.includes(
    "What this schedule runs has changed since you allowed it, so its runs do not use your GitHub account.")));
  assert.match(changed, />Allow again, read only</);
  // Nothing says it is allowed, and nothing a click could flip or raise without the person being told.
  assert.doesNotMatch(changed, /role="switch"/);
  assert.doesNotMatch(changed, /acts as you, read and write/);
  assert.doesNotMatch(changed, /Make it read only|Allow read and write/);
  // The same record for what the schedule still runs: its level, its switch and the other level.
  const fresh = schedule(false);
  assert.ok(info(fresh).some((text) => text.includes("Code in this schedule's runs acts as you, read and write")));
  assert.match(fresh, />read and write</);
  assert.match(fresh, /role="switch"[^>]*aria-checked="true"|aria-checked="true"[^>]*role="switch"/);
  assert.match(fresh, />Make it read only</);
  assert.doesNotMatch(fresh, /has changed since you allowed it/);
});

test("a service nothing asks for is offered under Add a connection, not drawn as a block", () => {
  const html = draw([
    row({}),
    row({ entry: "google_workspace", title: "Google Workspace", kinds: ["sign_in"], state: "needs_connection",
          kind: "", scope: "", account: "", last4: "", listed: false, description: "Mail and files" }),
  ]);
  assert.match(html, />GitHub</);
  assert.doesNotMatch(html, />Google Workspace</);
  assert.doesNotMatch(html, /Mail and files/);
  assert.match(html, /Add a connection/);
  // With every service listed there is nothing to add; with none listed the list says so.
  assert.doesNotMatch(draw([row({})]), /Add a connection/);
  const empty = draw([row({ state: "needs_connection", kind: "", listed: false })]);
  assert.match(empty, /Nothing in this organization asks for one of your accounts yet\./);
  assert.match(empty, /Add a connection/);
  assert.doesNotMatch(empty, />Connect</);
});


test("a connected GitHub sign-in says where it reaches and links to installing the app elsewhere", () => {
  const html = draw([row({
    kind: "sign_in", kinds: ["token", "sign_in"], last4: "", account: "ada-lovelace",
    sign_in_reach: "A sign-in reaches only where the app is installed.",
    install_url: "https://github.com/apps/motet/installations/new",
    installations: [{ account: "acme-corp", repositories: "selected" }],
  })]);
  assert.match(html, /as ada-lovelace · Signed in/);
  assert.ok(info(html).some((text) => text.includes("Reaches acme-corp (selected repositories), where the app is installed.")));
  assert.match(html, /href="https:\/\/github\.com\/apps\/motet\/installations\/new" target="_blank" rel="noopener noreferrer"/);
  assert.match(html, />Install the app on an account or organization</);
  // A pasted token says nothing about an app.
  const token = draw([row({ kinds: ["token", "sign_in"], sign_in_reach: "A sign-in reaches only where the app is installed.",
                            install_url: "https://github.com/apps/motet/installations/new" })]);
  assert.doesNotMatch(token, /Install the app/);
  assert.doesNotMatch(token, /where the app is installed/);
});

test("a use the organization does not allow has no switch and no Allow, and the row says why", () => {
  const narrowed = { not_offered: false, read_only: false, not_for_agent_code: false, not_for_skills_bundles: true };
  const html = draw([row({
    narrowed,
    asked_by: [{ consumer: "mcp:github", server_id: "github", title: "GitHub server" },
               { consumer: "bundle:gh-skills", title: "gh-skills", bundle_id: "gh-skills", bundle_type: "skills",
                 access: "write", publisher: "vendor", hosts: ["api.github.com"] }],
    uses: [{ consumer: "mcp:github", project_id: "research", allowed: true, on: true },
           { consumer: "bundle:gh-skills", project_id: "research", allowed: true, on: true, access: "write",
             asked: "write" }],
  })]);
  assert.ok(info(html).includes("Your organization doesn't let skills use GitHub."));
  assert.match(html, />Not allowed</);
  // The server's switch stays: an MCP server the organization installed is not narrowed.
  assert.equal(html.match(/role="switch"/g)?.length, 1);
  assert.doesNotMatch(html, />Allow</);
});

test("a service the organization added names the organization and where a token goes, and is offered by name", () => {
  const crm = row({
    entry: "org_acme_crm", title: "Acme CRM", source: "organization", added_by: "acme", sent_to: ["api.crm.example"],
    state: "connected", account: "", last4: "abcd",
  });
  const html = draw([crm]);
  assert.match(html, />from acme</);
  assert.ok(info(html).some((text) => text.includes("Added by acme · sent to api.crm.example")));
  assert.doesNotMatch(draw([row({})]), /Added by|from acme/);
  // Not yet connected and nothing asks for it: "Add a connection" offers it, naming the organization.
  const addable = draw([row({}), { ...crm, state: "needs_connection", kind: "", listed: false }]);
  assert.match(addable, /Add a connection/);
});

test("a use allowed before the organization changed where the service goes waits with Allow again", () => {
  const html = draw([row({
    entry: "org_acme_crm", title: "Acme CRM", added_by: "acme", sent_to: ["api.crm.example"],
    asked_by: [{ consumer: "mcp:crm", server_id: "crm", title: "CRM server" }],
    uses: [{ consumer: "mcp:crm", project_id: "research", allowed: true, on: true, service_changed: true }],
  })]);
  assert.ok(info(html).some((text) => text.includes("Your organization changed where Acme CRM is sent since you allowed this")));
  assert.match(html, />Allow again</);
  assert.doesNotMatch(html, /role="switch"/);
});

test("the tools that act as the organization are named by its account, with nothing to switch", () => {
  const html = renderToStaticMarkup(
    <LockboxEntries entries={[row({})]} projectId="research" getHeaders={() => ({})} onChanged={() => undefined}
      organizationServers={[
        { server_id: "deepl", title: "DeepL", entry: "deepl", service_title: "DeepL", account: "acme-bot" },
        { server_id: "crm", title: "CRM", entry: "org_crm", service_title: "Acme CRM", account: "" },
      ]} />).replace(/&#x27;/g, "'");
  assert.match(html, /Tools that act as your organization/);
  assert.match(html, />as acme-bot</);
  assert.ok(info(html).some((text) => /DeepL acts as acme-bot at DeepL, your organization's account, whoever uses it/.test(text)));
  assert.ok(info(html).some((text) => /CRM acts as your organization at Acme CRM, whoever uses it. Your organization hasn't set up/.test(text)));
  // None without such a server.
  assert.doesNotMatch(draw([row({})]), /act as your organization/);
});

test("an account is one summary line until opened, and opens by itself when it needs the person", () => {
  const github = { consumer: "mcp:github", server_id: "github", title: "GitHub server" };
  const quiet = draw([row({ asked_by: [github],
    uses: [{ consumer: "mcp:github", project_id: "research", allowed: true, on: true }] })], { expanded: false });
  assert.match(quiet, /as ada-lovelace · Token ending 4f2a · Used by 1 tool/);
  assert.match(quiet, /aria-expanded="false"/);
  assert.doesNotMatch(quiet, /role="switch"|>Disconnect</);
  // Something waits for the person's OK: the account is open.
  const waiting = draw([row({ asked_by: [github] })], { expanded: false });
  assert.match(waiting, /aria-expanded="true"/);
  assert.match(waiting, />Allow</);
  // Nothing uses it yet.
  assert.match(draw([row({})], { expanded: false }), /Not used yet/);
});

test("uses of what is no longer installed fold into one line with Forget", () => {
  const html = draw([row({
    asked_by: [{ consumer: "mcp:github", server_id: "github", title: "GitHub server" }],
    uses: [{ consumer: "mcp:github", project_id: "research", allowed: true, on: true },
           { consumer: "mcp:old_server", project_id: "research", allowed: true, on: true },
           { consumer: "bundle:gone-tools", project_id: "research", allowed: true, on: false }],
  })]);
  assert.match(html, /2 no longer installed/);
  assert.match(html, />Forget</);
  assert.ok(info(html).includes("old_server, gone-tools"));
  // Folded away, they count for nothing in the summary and have no switch of their own.
  assert.match(html, /Used by 1 tool</);
  assert.equal(html.match(/role="switch"/g)?.length, 1);
});

test("the default for all chats is set in the Lockbox, with a switch that asks first", () => {
  const github = row({ code_reaches: "`gh` and `git` to github.com" });
  const names = { chats: {}, workspaces: {} };
  const html = renderToStaticMarkup(
    <LockboxEntries entries={[github]} projectId="research" getHeaders={() => ({})} onChanged={() => undefined}
      expanded offerAllChats useNames={names} />).replace(/&#x27;/g, "'");
  assert.match(html, />Workspaces</);
  assert.match(html, /All my chats in this project/);
  assert.match(html, /role="switch"[^>]*aria-checked="false"|aria-checked="false"[^>]*role="switch"/);
  // Offered while off, it is not a use: the summary does not count it.
  assert.match(html, /Not used yet/);
  // Not where the project's setting is off, and not for a service no workspace can use.
  const off = renderToStaticMarkup(
    <LockboxEntries entries={[github]} projectId="research" getHeaders={() => ({})} onChanged={() => undefined}
      expanded useNames={names} />);
  assert.doesNotMatch(off, /All my chats in this project/);
  const plain = renderToStaticMarkup(
    <LockboxEntries entries={[row({})]} projectId="research" getHeaders={() => ({})} onChanged={() => undefined}
      expanded offerAllChats useNames={names} />);
  assert.doesNotMatch(plain, /All my chats in this project/);
});
