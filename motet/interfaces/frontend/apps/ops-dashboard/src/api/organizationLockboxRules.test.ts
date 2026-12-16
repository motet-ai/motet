/**
 * Motet - Ops Dashboard - Organization lockbox rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The Credentials tabs' names and order, and what Credentials ›
 *     Organization accounts says: an account's line and the facts behind
 *     its info icon, a server's pill, the project note, what
 *     each server does with it, a share's line, "Needs you" for a refused
 *     run and a token to replace, which declared names a share can be
 *     given (no pattern, none shared already), and what removing says.
 *
 * Dependencies:
 *     - node:test, node:assert
 *
 * Usage:
 *     npx tsx --test src/api/organizationLockboxRules.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  ALLOW_USE_AGAIN, CREDENTIALS_TABS, ORG_LOCKBOX_INTRO, SHARE_AGAIN, TOOL_SECRETS_INTRO, accountLine, accountMore,
  needsYouLine, patternHint, projectNote, reconnectWords, removeWarning, shareChangedLine, shareLine, shareable,
  sharingNote, useChangedLine, useLine, usePill, type NeedsYouRow, type OrgEntryRow,
} from "./organizationLockboxRules";

const row = (extra: Partial<OrgEntryRow> = {}): OrgEntryRow => ({
  entry: "github", title: "GitHub", source: "platform", state: "connected", kind: "token", scope: "organization",
  project_id: null, account: "acme-bot", last4: "4f2a", expires_at: null, checked_at: null, reconnect_reason: "",
  made_by: "ada", made_at: null, used_by: [], shared_with: [], replaces: null, ...extra,
});

test("the Credentials tabs read Your lockbox, Organization accounts, Tool and skill secrets, All stored credentials", () => {
  assert.deepEqual(Object.values(CREDENTIALS_TABS),
    ["Your lockbox", "Organization accounts", "Tool and skill secrets", "All stored credentials"]);
  for (const words of [ORG_LOCKBOX_INTRO, TOOL_SECRETS_INTRO]) {
    assert.equal(words.split(/(?<=\.)\s/).length, 1, words);
  }
});

test("an account says who it acts as and its last four; where it serves and who saved it are a hover away", () => {
  assert.equal(accountLine(row()), "As acme-bot · token ending 4f2a");
  assert.equal(accountLine(row({ account: "" })), "Token ending 4f2a");
  assert.equal(accountLine(row({ account: "", last4: "" })), "Token");
  assert.equal(accountLine(row({ kind: "" })), "");
  assert.deepEqual(accountMore(row()), ["All projects", "Saved by ada"]);
  assert.deepEqual(accountMore(row({ scope: "project", made_by: "", expires_at: "2027-01-02T00:00:00" })),
    ["Only this project", "Expires 2027-01-02"]);
});

test("a server's pill says whose name it acts in; the project is named only when it is not the default one", () => {
  assert.equal(usePill({ acts_as: "organization" }, "acme-bot"), "As acme-bot");
  assert.equal(usePill({ acts_as: "organization" }, ""), "As the organization");
  assert.equal(usePill({ acts_as: "caller" }, "acme-bot"), "Shared names only");
  assert.equal(projectNote("default"), "");
  assert.equal(projectNote(""), "");
  assert.equal(projectNote("research"), "Uses and shares are for the project research.");
});

test("why an account needs a new token, in words", () => {
  assert.equal(reconnectWords("check_failed"), "the service refused it");
  assert.equal(reconnectWords(""), "it stopped working");
});

test("each server says what it does with the organization's token", () => {
  const org = { acts_as: "organization" as const, title: "DeepL", on: true, recorded: true };
  assert.equal(useLine(org, "acme-bot"), "Acts as acme-bot for everyone who uses it in this project.");
  assert.match(useLine({ ...org, on: false }, ""), /the organization's account .*Off until you switch it on/);
  const caller = { acts_as: "caller" as const, title: "GitHub", on: true, recorded: true };
  assert.match(useLine(caller, "acme-bot"), /Acts as each person.*only for the names it is shared with/);
  assert.match(useLine({ ...caller, recorded: false, on: false }, ""), /until you switch it on/);
  assert.match(sharingNote("acme-bot"), /act as acme-bot through each server under Used by that you switch on\. Sharing switches no server on\./);
});

test("a server's use from before the organization changed its service waits for Allow again", () => {
  assert.equal(useChangedLine("Acme CRM"), "Your organization changed where Acme CRM is sent since this was switched "
    + "on, so it uses nothing until you allow it again.");
  assert.equal(ALLOW_USE_AGAIN, "Allow again");
});

test("a share made for an earlier version of the organization's service waits for Share again", () => {
  assert.equal(shareChangedLine({ principal: "triage/bot" }, "Acme CRM"), "Your organization made Acme CRM again "
    + "since this was shared, so runs of triage/bot use nothing until you share it again.");
  assert.equal(SHARE_AGAIN, "Share again");
});

test("a share and a refused run are said in words", () => {
  assert.equal(shareLine({ principal: "triage/bot", bundle: "triage" }),
    "Runs of triage/bot, declared by the triage bundle, use this entry.");
  assert.match(shareLine({ principal: "triage/bot", bundle: "" }), /no installed bundle declares it now/);
  const refused: NeedsYouRow = { what: "share", entry: "github", title: "GitHub", principal: "triage/bot",
    bundle: "triage", consumer: "mcp:github", project_id: "default", at: 1, reason: "" };
  assert.equal(needsYouLine(refused, "default"), "Work that runs as triage/bot (from the triage bundle) called github "
    + "and was refused: no GitHub entry is shared with it.");
  assert.match(needsYouLine({ ...refused, project_id: "research" }, "default"), /called github in research/);
  assert.match(needsYouLine({ ...refused, what: "reconnect", reason: "expired" }, "default"),
    /The GitHub token needs replacing: it expired/);
});

test("a share is offered only for a declared name it is not shared with yet, never a pattern", () => {
  const body = { service_principals: [
    { principal: "triage/bot", bundle: "triage" }, { principal: "triage/jobs/*", bundle: "triage" },
    { principal: "crm", bundle: "crm" }] };
  const shared = row({ shared_with: [{ principal: "crm", project_id: "default", bundle: "crm", by: "ada", since: 1 }] });
  assert.deepEqual(shareable(body, shared).map((p) => p.principal), ["triage/bot"]);
  assert.equal(patternHint(body), "Also any name these cover: triage/jobs/* (triage).");
  assert.equal(patternHint({ service_principals: [] }), "");
});

test("removing says what stops, and that it can't be undone", () => {
  const used = row({
    used_by: [{ consumer: "mcp:deepl", server_id: "deepl", title: "DeepL", acts_as: "organization", on: true, recorded: true }],
    shared_with: [{ principal: "triage/bot", project_id: "default", bundle: "triage", by: "ada", since: 1 }],
  });
  assert.equal(removeWarning(used), "Removes the organization's GitHub token for all projects. The server that uses it "
    + "stops at once. What it is shared with is forgotten where no other token takes its place. This can't be undone.");
  assert.equal(removeWarning(row({ scope: "project" })),
    "Removes the organization's GitHub token for this project. This can't be undone.");
});
