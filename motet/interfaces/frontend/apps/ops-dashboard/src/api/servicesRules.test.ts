/**
 * Motet - Ops Dashboard - Services rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What Credentials › Services says of a service: whose it is and its
 *     short description, what it is connected with, the first host it is
 *     sent to and how many more, what uses it as Tools and Skills, its
 *     people, and the organization's switches
 *     as tags and as the change dialog's summary; the Change button's
 *     accessible name, where a host may wrap, and the table's widths. A
 *     sign-in's form: its addresses, scopes, parameters and client held to
 *     the API's limits, what a change that moves it warns, its body, and
 *     the callback to register with the provider.
 *
 * Dependencies:
 *     - node:test, node:assert
 *
 * Usage:
 *     npx tsx --test src/api/servicesRules.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import {
  NARROWING_SWITCHES, SERVICES_COLUMN_WIDTHS, SERVICES_TABLE_MIN_WIDTH, changeLabel,
  hostParts, impliedByNotOffered, narrowingChanged, narrowingTags, narrowingWords, originText, ownService, peopleText,
  sentToSummary, serviceSubline, shortDescription, sourceText, takesText, usedByGroups,
  MAX_HOSTS, REFUSED_HEADERS, SLUG_PATTERN, EMPTY_FORM, formBody, formProblems, hostProblem, movedWords, removalWords, removeButton,
  slugFromTitle, type ServiceNarrowing, type TokenServiceForm,
  EMPTY_SIGN_IN_FORM, addressProblem, callbackUrl, paramProblem, signInBody, signInHosts, signInMovedWords,
  signInProblems, type SignInServiceForm,
} from "./servicesRules";

/** Every switch off: the service as the platform defines it. */
const NOT_NARROWED: ServiceNarrowing = {
  not_offered: false, read_only: false, not_for_agent_code: false, not_for_skills_bundles: false,
};

test("a service says whose it is and what a person connects it with", () => {
  assert.equal(sourceText("platform"), "Platform service");
  assert.ok(ownService({ source: "organization" }));
  assert.ok(!ownService({ source: "platform" }));
  assert.equal(sourceText("organization"), "Added by your organization");
  assert.equal(takesText(["token", "sign_in"]), "Sign-in or token");
  assert.equal(takesText(["sign_in"]), "Sign-in");
  assert.equal(takesText(["token"]), "Token");
  assert.equal(takesText([]), "—");
});

test("the line under a service's name says whose it is and a short description, never a web address", () => {
  assert.equal(originText({ source: "platform" }, "acme"), "Platform");
  assert.equal(originText({ source: "organization" }, "acme"), "From acme");
  assert.equal(originText({ source: "organization" }, ""), "From your organization");
  // A remote MCP server's sign-in names the organization and what it is, never the server's id.
  assert.equal(originText({ source: "organization", mcp_server: "supabase" }, "acme"),
               "From acme · sign-in for its MCP server");
  assert.equal(sourceText("organization", "supabase"), "Sign-in for its MCP server");
  assert.equal(shortDescription("Repositories, issues and pull requests. Uses https://api.github.com for calls."),
    "Repositories, issues and pull requests.");
  assert.equal(shortDescription("The CRM (https://crm.example/docs) API"), "The CRM API");
  assert.equal(shortDescription(""), "");
  assert.ok(shortDescription("x".repeat(200)).length <= 80);
  assert.ok(shortDescription("x".repeat(200)).endsWith("…"));
  assert.equal(serviceSubline({ source: "organization", description: "Acme's CRM. Long words." }, "acme"),
    "From acme · Acme's CRM.");
  assert.equal(serviceSubline({ source: "platform", description: "" }, "acme"), "Platform");
});

test("Sent to shows the first host and how many more", () => {
  assert.deepEqual(sentToSummary(["api.github.com", "github.com", "uploads.github.com"]), { first: "api.github.com", more: 2 });
  assert.deepEqual(sentToSummary(["api.crm.example"]), { first: "api.crm.example", more: 0 });
  assert.deepEqual(sentToSummary(undefined), { first: "", more: 0 });
});

test("what uses a service is grouped as Tools (servers, then tools bundles) and Skills, as Manage's menu is", () => {
  assert.deepEqual(usedByGroups([
    { kind: "tools_bundle", id: "crm-tools", title: "crm-tools" },
    { kind: "mcp_server", id: "github", title: "GitHub" },
    { kind: "skills_bundle", id: "gh-skills", title: "" },
  ]), [
    { label: "Tools", names: ["GitHub", "crm-tools"] },
    { label: "Skills", names: ["gh-skills"] },
  ]);
  assert.deepEqual(usedByGroups([{ kind: "skills_bundle", id: "gh-skills", title: "GitHub skills" }]),
    [{ label: "Skills", names: ["GitHub skills"] }]);
  assert.deepEqual(usedByGroups(undefined), []);
});

test("people are counted, with how many need to reconnect", () => {
  assert.equal(peopleText({ connected: 0, needs_reconnect: 0 }), "Nobody yet");
  assert.equal(peopleText({ connected: 4, needs_reconnect: 0 }), "4 connected");
  assert.equal(peopleText({ connected: 4, needs_reconnect: 1 }), "4 connected, 1 needs to reconnect");
  assert.equal(peopleText({ connected: 4, needs_reconnect: 2 }), "4 connected, 2 need to reconnect");
});

test("the switches show as tags, and not offered stands for the refusals it already makes", () => {
  assert.deepEqual(narrowingTags(NOT_NARROWED), []);
  assert.deepEqual(narrowingTags(undefined), []);
  assert.deepEqual(narrowingTags({ ...NOT_NARROWED, read_only: true, not_for_skills_bundles: true }).map((t) => t.text),
    ["Not for skills", "Read only"]);
  assert.deepEqual(narrowingTags({ ...NOT_NARROWED, not_offered: true, read_only: true }).map((t) => t.text),
    ["Not offered here"]);
  const offered = { ...NOT_NARROWED, not_offered: true };
  assert.deepEqual(NARROWING_SWITCHES.filter((s) => impliedByNotOffered(s.key, offered)).map((s) => s.key),
    ["not_for_agent_code", "not_for_skills_bundles", "read_only"]);
  assert.ok(!impliedByNotOffered("not_offered", offered));
});

test("the dialog says what the switches will do, and that installed servers and tools bundles are not affected", () => {
  assert.equal(narrowingWords(NOT_NARROWED, "GitHub"), "GitHub works as the platform defines it.");
  assert.equal(narrowingWords(NOT_NARROWED, "Acme CRM", true), "Acme CRM works as your organization defines it.");
  assert.equal(narrowingWords({ ...NOT_NARROWED, read_only: true }, "GitHub"),
    "The agent's own code, schedules and skills can only read with it. MCP servers and tools bundles you installed are not affected.");
  assert.equal(narrowingWords({ ...NOT_NARROWED, not_for_agent_code: true, read_only: true }, "GitHub"),
    "The agent's own code and schedules can't use GitHub; skills can only read with it. MCP servers and tools bundles you installed are not affected.");
  assert.equal(narrowingWords({ ...NOT_NARROWED, not_for_agent_code: true, not_for_skills_bundles: true, read_only: true }, "GitHub"),
    "The agent's own code, schedules and skills can't use GitHub. MCP servers and tools bundles you installed are not affected.");
  assert.match(narrowingWords({ ...NOT_NARROWED, not_offered: true }, "GitHub"), /^GitHub won't be offered here/);
  assert.ok(narrowingChanged(NOT_NARROWED, { ...NOT_NARROWED, read_only: true }));
  assert.ok(!narrowingChanged(NOT_NARROWED, { ...NOT_NARROWED }));
});

test("each Change button is named for its service", () => {
  assert.equal(changeLabel({ title: "Google Workspace" }), "Change Google Workspace");
  assert.equal(changeLabel({ title: "GitHub" }), "Change GitHub");
});

test("a host wraps only after a dot, and its parts join back to the host", () => {
  assert.deepEqual(hostParts("objects.githubusercontent.com"), ["objects.", "githubusercontent.", "com"]);
  assert.deepEqual(hostParts("*.googleapis.com"), ["*.", "googleapis.", "com"]);
  assert.deepEqual(hostParts("localhost"), ["localhost"]);
  for (const host of ["api.github.com", "*.googleapis.com"]) assert.equal(hostParts(host).join(""), host);
});

test("the table keeps its columns wide enough to read from 1024 px up, and scrolls below their sum", () => {
  const widths = Object.values(SERVICES_COLUMN_WIDTHS);
  assert.equal(SERVICES_TABLE_MIN_WIDTH, widths.reduce((a, b) => a + b, 0));
  // "connected" and "Workspace" fit a column on one line; the whole table fits a 1024 px window less Manage's
  // left sidebar (228 px) with a little sideways scroll at most, and none with the sidebar folded (64 px).
  assert.ok(Math.min(...widths) >= 96);
  assert.ok(SERVICES_TABLE_MIN_WIDTH <= 1024 - 64 - 48);
});

const FORM: TokenServiceForm = {
  ...EMPTY_FORM, title: "Acme CRM", hosts: ["api.crm.example"], header_format: "named", header_name: "X-API-Key",
  check_url: "https://api.crm.example/me",
};

test("a token service's form is held to the API's limits while it is typed", () => {
  assert.deepEqual(formProblems(FORM, true), []);
  assert.equal(slugFromTitle("Acme CRM (prod)"), "acme_crm_prod");
  assert.equal(slugFromTitle("42"), "");
  assert.deepEqual(formProblems({ ...FORM, title: "42" }, true), ["Give the service an id."]);
  assert.deepEqual(formProblems({ ...FORM, title: "42", id: "crm" }, true), []);
  assert.match(formProblems({ ...FORM, id: "Bad-Id" }, true)[0], /2 to 31 lower-case/);
  assert.deepEqual(formProblems({ ...FORM, id: "Bad-Id" }, false), []);  // an id is chosen only when adding
  assert.equal(hostProblem("*.crm.example"), "*.crm.example is a pattern. Name each host exactly.");
  assert.match(hostProblem("https://api.crm.example"), /Leave out https/);
  assert.match(hostProblem("10.0.0.1"), /is an address/);
  assert.match(hostProblem("crm"), /not a host name like/);
  assert.match(hostProblem("API.crm.example"), /lower case/);
  assert.equal(hostProblem("api.crm.example"), "");
  const six = ["a", "b", "c", "d", "e", "f"].map((h) => `${h}.crm.example`);
  assert.ok(formProblems({ ...FORM, hosts: six }, true).includes("Name at most 5 hosts."));
  assert.ok(formProblems({ ...FORM, hosts: [] }, true).includes("Name at least one host the token is sent to."));
  assert.ok(formProblems({ ...FORM, header_name: "Cookie" }, true).includes("A token cannot go in the Cookie header."));
  assert.ok(formProblems({ ...FORM, header_name: "" }, true).includes("Name the header: letters, digits and dashes."));
  assert.deepEqual(formProblems({ ...FORM, header_format: "bearer", header_name: "" }, true), []);
  assert.ok(formProblems({ ...FORM, check_url: "https://elsewhere.example/me" }, true)
    .includes("The check address is on one of the service's hosts."));
  assert.ok(formProblems({ ...FORM, check_url: "http://api.crm.example/me" }, true)
    .includes("The check address is an https address."));
  assert.ok(formProblems({ ...FORM, check_url: "https://api.crm.example/me?key=1" }, true)
    .includes("The check address has no port, user or query."));
  assert.deepEqual(formProblems({ ...FORM, check_url: "" }, true), []);
});

test("the body sent is trimmed, a Bearer header names no header, and only adding sends an id", () => {
  const body = formBody({ ...FORM, header_format: "bearer", hosts: [" api.crm.example", "api.crm.example"], id: "crm",
                          check_url: "", account_field: "email" }, true);
  assert.deepEqual(body, { title: "Acme CRM", description: "", help: "", hosts: ["api.crm.example"],
                           header_format: "bearer", header_name: "", check_url: "", account_field: "", id: "crm" });
  assert.equal("id" in formBody(FORM, false), false);
});

test("the warning that people are asked again names how many (whether a change asks is the server's preview)", () => {
  assert.equal(movedWords("Acme CRM", 3), "This changes where Acme CRM's tokens are sent. The 3 people who connected it "
    + "will be asked to allow each use again before anything uses it.");
  assert.match(movedWords("Acme CRM", 1), /The 1 person who connected it/);
  assert.match(movedWords("Acme CRM", 0), /Anyone who connects it/);
});

test("removing a service says how many people lose a connection, on its button too", () => {
  const removal = { service: "org_acme_crm", title: "Acme CRM", people: 3, entries: 4 };
  assert.equal(removalWords(removal), "3 people lose their connection to it, and the tokens they saved are deleted. "
    + "What they allowed to use it is forgotten. This can't be undone.");
  assert.equal(removeButton(removal), "Remove, disconnecting 3 people");
  assert.equal(removeButton({ ...removal, people: 1 }), "Remove, disconnecting 1 person");
  assert.match(removalWords({ ...removal, people: 1 }), /^1 person loses their connection/);
  assert.equal(removeButton({ ...removal, people: 0 }), "Remove");
  assert.equal(removalWords({ ...removal, people: 0 }), "Nobody has connected it. This can't be undone.");
});


const SIGN_IN: SignInServiceForm = {
  ...EMPTY_SIGN_IN_FORM, title: "Acme CRM", auth_url: "https://login.crm.example/oauth/authorize",
  token_url: "https://login.crm.example/oauth/token", scopes: ["contacts.read"], params: { access_type: "offline" },
  client_id: "motet-acme", client_secret: "fake-secret", hosts: ["api.crm.example"],
};

test("a sign-in's addresses are https on an exact host, with no port, user or query", () => {
  assert.equal(addressProblem("https://login.crm.example/a", "sign-in address"), "");
  assert.match(addressProblem("http://login.crm.example/a", "sign-in address"), /https address/);
  assert.match(addressProblem("https://203.0.113.9/a", "token address"), /is an address/);
  assert.match(addressProblem("https://[2001:db8::1]/a", "token address"), /not a host name/);
  assert.match(addressProblem("https://login.crm.example/a?client_id=x", "sign-in address"), /no port, user or query/);
  assert.match(addressProblem("https://login.crm.example:8443/a", "token address"), /no port/);
  assert.deepEqual(signInHosts(SIGN_IN), ["login.crm.example"]);
});

test("a sign-in's form says every reason it cannot be saved yet", () => {
  assert.deepEqual(signInProblems(SIGN_IN, true), []);
  const bad = signInProblems({
    ...SIGN_IN, auth_url: "", token_url: "http://x.example/t", scopes: ["a b"], params: { prompt: "always" },
    client_id: "has space", client_secret: "", hosts: [], check_url: "https://elsewhere.example/me",
  }, true);
  for (const words of ["Enter the sign-in address.", "token address is an https", "a b is not a scope",
                       "prompt takes", "Enter the client id", "Enter the client secret.",
                       "Name at least one host the access token is sent to.", "on the sign-in's own host"]) {
    assert.ok(bad.some((why) => why.includes(words)), `${words}: ${JSON.stringify(bad)}`);
  }
  assert.equal(paramProblem("redirect_uri", "x"), "redirect_uri is not a parameter a sign-in may send.");
  assert.equal(paramProblem("access_type", "offline"), "");
  assert.equal(paramProblem("prompt", "login consent"), "");
  // A check on the sign-in's own host is a userinfo address.
  assert.deepEqual(signInProblems({ ...SIGN_IN, check_url: "https://login.crm.example/oauth/userinfo" }, true), []);
});

test("changing keeps the stored secret unless the client id changes", () => {
  const stored = { ...SIGN_IN, client_secret: "" };
  assert.deepEqual(signInProblems(stored, false, true, stored), []);
  assert.deepEqual(signInProblems({ ...stored, client_id: "another" }, false, true, stored),
                   ["A new client id needs its secret."]);
  assert.deepEqual(signInProblems(stored, false, false, stored), ["Enter the client secret."]);
  assert.match(signInProblems({ ...SIGN_IN, client_secret: "a\nb" }, true).join(" "), /line break/);
});

test("the warning that people sign in again names how many (whether a change asks is the server's preview)", () => {
  assert.match(signInMovedWords("Acme CRM", 3), /The 3 people who signed in will have to sign in again/);
});

test("the body is trimmed, once each, with empty parameters left out, and the callback is the stack's", () => {
  const body = signInBody({ ...SIGN_IN, id: " crm ", scopes: ["a", " a", ""], params: { access_type: "", prompt: " consent " },
                            hosts: ["api.crm.example", "api.crm.example"], header_name: "X-Ignored" }, true);
  assert.deepEqual([body.id, body.scopes, body.params, body.hosts, body.header_name],
                   ["crm", ["a"], { prompt: "consent" }, ["api.crm.example"], ""]);
  assert.equal(callbackUrl("https://motet.example/", "acme", "org_acme_crm"),
               "https://motet.example/api/v1/oauth/organizations/acme/org_acme_crm/callback");
  // Before an id is typed the dialog shows "…" in its place, as it is.
  assert.equal(callbackUrl("https://motet.example", "acme", "org_…"),
               "https://motet.example/api/v1/oauth/organizations/acme/org_…/callback");
});


/** The server's rules (written by tests/unit/core/security/test_lockbox_rules_fixture.py). */
const RULES = JSON.parse(readFileSync(new URL(
  "../../../../packages/motet-client/src/api/fixtures/lockboxRules.json", import.meta.url), "utf8"));

test("the form's rules are the server's: headers, the id's pattern, the hosts and how many", () => {
  assert.deepEqual([...REFUSED_HEADERS].sort(), RULES.refused_headers);
  assert.equal(MAX_HOSTS, RULES.max_hosts);
  assert.equal(SLUG_PATTERN.source, RULES.slug_pattern);
  for (const [host, ok] of Object.entries(RULES.hosts as Record<string, boolean>)) {
    assert.equal(hostProblem(host) === "", ok, host);
  }
});
