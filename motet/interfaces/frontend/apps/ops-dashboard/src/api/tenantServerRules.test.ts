/**
 * Motet - Ops Dashboard - Tenant MCP Server Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The status word, the review rows a first and a later review start
 *     from, the change words, the server id a URL, an image or a package suggests,
 *     an image server's form: its reference, arguments and environment;
 *     and the seat classes a picker offers under the organization's plan.
 *
 * Usage:
 *     npx tsx --test src/api/tenantServerRules.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  changeCount, changeSummary, galleryRows, patchTool, galleryScope, gallerySignIn, imageBlockFrom, imageFormFrom, imageFormProblem, instanceWords, imageRefProblem, parseArgs, parseServerJson, resolvableTag, parseEnv, removeWhat, reviewRows, serverIdProblem, signInEntry,
  packageFormProblem, packageLabel, questionsSentence, serverNotes, serverStatus, serverWhere, signInSentence, suggestPackageServerId, suggestServerId,
  peopleAccountWords, trustChangesWarning,
} from "./tenantServerRules";
import type { ListedTool, ReviewedTool, TenantServer } from "./tenantServers";
import { MCP_SIZE_CLASSES, offeredMcpClasses } from "./sizeClasses";

const listed = (name: string, extra: Partial<ListedTool> = {}): ListedTool => ({
  name, description: `${name} things`, inputSchema: { type: "object" }, ...extra,
});

const server = (extra: Partial<TenantServer> = {}): TenantServer => ({
  server_id: "linear", version: "1.0.0", kind: "remote", url: "https://mcp.linear.app/mcp", image: null,
  auth: "key", key_header: "",
  visibility: "tenant", lifecycle_duration: "idle_timeout", tools: [], enabled: true, key_stored: true, sign_in: null, connected: null, changes: null,
  ...extra,
});

test("a server's status reads off, review, unreachable, sign-in, then ready", () => {
  assert.equal(serverStatus(server({ enabled: false })).word, "Turned off");
  assert.equal(serverStatus(server(), { status: "disabled", disabled: true }).word, "Turned off");
  assert.equal(serverStatus(server({ changes: { new: ["a"] } }), { status: "running" }).word, "Needs review");
  assert.equal(serverStatus(server({ changes: { new: ["a"] }, trust_changes: true }), { status: "running" }).word,
    "Tools changed");
  assert.deepEqual(serverStatus(server(), { status: "running" }), { word: "Running", tone: "success" });
  // Nothing of it runs and its last start failed: that is said before anything about its tools.
  assert.deepEqual(serverStatus(server({ changes: { new: ["a"] } }), { status: "failed", failed_instances: 1 }),
    { word: "Failed to start", tone: "error" });
  assert.deepEqual(serverNotes({ status: "failed", failed_instances: 1 }), []);
  assert.deepEqual(serverNotes({ status: "running", failed_instances: 2, needs_sign_in: 1 }),
    ["2 instances did not start", "1 person must sign in again"]);
  assert.deepEqual(serverNotes({ status: "disabled", disabled: true, needs_sign_in: 3 }), []);
  assert.deepEqual(serverNotes(null), []);
  assert.match(questionsSentence(true), /may answer or decline/);
  assert.match(questionsSentence(false), /declined for the person/);
  // A server no one has called yet is ready: its seat starts on its first call.
  assert.deepEqual(serverStatus(server(), { status: "not_started", last_error: "x" }), { word: "Ready", tone: "success" });
  assert.equal(serverStatus(server(), null).word, "Ready");
});

test("the trust switch says what on means, for a shared server and for one with an instance per person", () => {
  assert.match(trustChangesWarning(false, false), /held to this review/);
  assert.match(trustChangesWarning(true, false), /offered to agents at once, without a review/);
  assert.match(trustChangesWarning(true, true), /offered to that person's agents at once, without a review/);
  for (const perPerson of [false, true]) {
    assert.match(trustChangesWarning(true, perPerson), /turn off stay off/);
    assert.match(trustChangesWarning(true, perPerson), /asks an approver before it runs/);
  }
});

test("a first review offers every tool that fits, each running without approval", () => {
  const rows = reviewRows([listed("list", { annotations: { readOnlyHint: true } }), listed("create"),
                           listed("huge", { unfit: "too big" })]);
  assert.deepEqual(rows.map((r) => [r.name, r.state, r.rule]),
    [["list", "offered", "none"], ["create", "offered", "none"], ["huge", "unfit", "none"]]);
});

test("a later review keeps each tool's choice and starts a new tool off", () => {
  const before: ReviewedTool[] = [
    { name: "list", description: "", inputSchema: {}, state: "offered", rule: "none" },
    { name: "delete", description: "", inputSchema: {}, state: "off", rule: "approve" },
  ];
  const rows = reviewRows([listed("list", { change: "description_changed" }), listed("delete"),
                           listed("archive", { change: "new" })], before);
  assert.deepEqual(rows.map((r) => [r.name, r.state, r.rule]),
    [["list", "offered", "none"], ["delete", "off", "approve"], ["archive", "off", "none"]]);
  assert.equal(rows[0].description, "list things");
});

test("changes read as counts by kind, each tool once", () => {
  const changes = { new: ["a", "b"], schema_changed: ["c"], removed: [], description_changed: ["c"] };
  assert.equal(changeSummary(changes), "2 new, 1 parameters changed, 1 description changed");
  assert.equal(changeCount(changes), 3);
  assert.equal(changeSummary(null), "");
});

test("a URL suggests a server id and the id rule is the API's shape", () => {
  assert.equal(suggestServerId("https://mcp.linear.app/mcp"), "linear");
  assert.equal(suggestServerId("https://mcp.supabase.com/mcp"), "supabase");
  assert.equal(suggestServerId("https://api.githubcopilot.com/mcp/"), "githubcopilot");
  assert.equal(suggestServerId("not a url"), "");
  assert.equal(serverIdProblem("linear"), null);
  assert.ok(serverIdProblem("Linear"));
  assert.ok(serverIdProblem(""));
});

test("an OAuth server's sign-in is the organization's own service, org_ and its id", () => {
  assert.equal(signInEntry("supabase"), "org_supabase");
  assert.equal(signInEntry("linear"), "org_linear");
});

test("Check and Remove say what the server signs in with", () => {
  assert.equal(signInSentence("none"), "Needs no sign-in");
  assert.equal(signInSentence("key"), "Signs in with a key");
  assert.equal(signInSentence("oauth"), "Each person signs in with their own account");
  assert.equal(signInSentence("token"), "Each person adds their own token to their lockbox");
  assert.match(removeWhat("token"), /lockbox entry stays theirs/);
  // A gallery row: the organization's key, a person's lockbox entry, or the plain kind.
  assert.equal(gallerySignIn({ auth: "key", org_key: true }), "your organization's key");
  assert.equal(gallerySignIn({ auth: "token", person_entry: "github" }),
    "each person's own token (their lockbox entry github)");
  assert.equal(gallerySignIn({ auth: "oauth" }), "each person signs in");
  assert.equal(gallerySignIn({ auth: "none", person_entry: "" }), "no sign-in");
  assert.match(gallerySignIn({ auth: "key", organization_entry: "deepl" }),
    /your organization's own deepl token, for everyone who uses it/);
  assert.match(gallerySignIn({ auth: "token", organization_entry: "github", entry_choice: true }),
    /one instance per person acts as each person, one per project as your organization/);
  assert.match(gallerySignIn({ auth: "key", organization_entry: "deepl" }),
    /installing it lets it use that token in this project; other projects in the organization's lockbox/);
  assert.equal(removeWhat("none"), "Its tools go.");
  assert.match(removeWhat("key"), /its key/);
  assert.match(removeWhat("oauth"), /every person's connection/);
});

const DIGEST = "ab".repeat(32);

test("an image server's form: a reference by digest, its id, arguments and plain environment", () => {
  assert.equal(imageRefProblem(`ghcr.io/acme/crm-mcp@sha256:${DIGEST}`), null);
  assert.match(imageRefProblem("ghcr.io/acme/crm-mcp:latest") ?? "", /by digest/);
  assert.match(imageRefProblem("") ?? "", /Name the server's image/);
  assert.equal(suggestServerId(`ghcr.io/acme/crm-mcp@sha256:${DIGEST}`), "crm_mcp");
  assert.equal(suggestServerId(`mcp/time@sha256:${DIGEST}`), "time");
  assert.deepEqual(parseArgs("--read-only\n\n  --region eu  "), ["--read-only", "--region eu"]);
  assert.deepEqual(parseEnv("REGION=eu\nMODE=a=b"), { env: { REGION: "eu", MODE: "a=b" }, problem: null });
  assert.match(parseEnv("not a pair").problem ?? "", /NAME=value/);
  const ref = `ghcr.io/acme/crm-mcp@sha256:${DIGEST}`;
  assert.match(imageFormProblem("ghcr.io/acme/crm-mcp:latest", "crm-mcp", "") ?? "", /by digest/);
  assert.match(imageFormProblem(ref, "  ", "") ?? "", /Name the program/);
  assert.match(imageFormProblem(ref, "crm-mcp", "bad") ?? "", /NAME=value/);
  assert.equal(imageFormProblem(ref, "crm-mcp", "REGION=eu"), null);
});

test("a server's row shows its URL, its image and where its signature stands, or its package and its audit", () => {
  assert.deepEqual(serverWhere(server()), { text: "https://mcp.linear.app/mcp", tag: null });
  const image = server({ kind: "image", url: "", image: {
    ref: `ghcr.io/acme/crm-mcp@sha256:${DIGEST}`, command: "crm-mcp", args: [], env: {}, key_env: "",
    size_class: "small", signature: { status: "unchecked", reason: "x" } } });
  assert.deepEqual(serverWhere(image), { text: `ghcr.io/acme/crm-mcp@sha256:${DIGEST}`, tag: "signature not checked" });
  const pkg = { registry: "npm" as const, name: "@acme/crm-mcp", version: "1.2.0", bin: "" };
  const built = (findings: number) => server({ kind: "image", url: "", image: {
    ref: "", package: pkg, command: "/opt/mcp/node_modules/.bin/crm-mcp", args: [], env: {}, key_env: "",
    size_class: "small", build: { packages: ["@acme/crm-mcp==1.2.0"], bin: "crm-mcp",
      findings: Array.from({ length: findings }, (_, i) => ({ package: "x", version: "1", id: `GHSA-${i}`, fix_versions: [], severity: ["LOW"] })) } } });
  assert.deepEqual(serverWhere(built(0)), { text: "npm @acme/crm-mcp 1.2.0", tag: "audit clean" });
  assert.deepEqual(serverWhere(built(2)), { text: "npm @acme/crm-mcp 1.2.0", tag: "2 audit findings" });
});

test("a package server's form needs the package's name, one exact version and plain environment", () => {
  assert.match(packageFormProblem("npm", "", "1.0.0", "") ?? "", /Name the npm package/);
  assert.match(packageFormProblem("npm", "@acme/crm-mcp", "^1.0.0", "") ?? "", /one exact version/);
  assert.match(packageFormProblem("pypi", "mcp server", "1.0", "") ?? "", /Name the PyPI package/);
  assert.match(packageFormProblem("pypi", "mcp-server-time", "2026.10.28", "bad") ?? "", /NAME=value/);
  assert.equal(packageFormProblem("pypi", "mcp-server-time", "2026.10.28", "TZ=UTC"), null);
  assert.equal(packageFormProblem("npm", "@acme/crm-mcp", "1.2.0-rc.1", ""), null);
  assert.equal(packageLabel({ registry: "pypi", name: "mcp-server-time", version: "2026.10.28" }),
    "PyPI mcp-server-time 2026.10.28");
});

test("a pasted server.json is read or says why not; a tag can be resolved, a digest needs no resolving", () => {
  assert.deepEqual(parseServerJson('{"name": "x"}'), { doc: { name: "x" }, problem: null });
  assert.equal(parseServerJson("[1]").problem, "A server.json is a JSON object");
  assert.equal(parseServerJson("{nope").problem, "This is not JSON");
  assert.equal(resolvableTag("ghcr.io/acme/crm-mcp:1.2.0"), true);
  assert.equal(resolvableTag(`ghcr.io/acme/crm-mcp@sha256:${DIGEST}`), false);
  assert.equal(resolvableTag(""), false);
});

test("a row says who shares the server's instances and how long they live", () => {
  assert.equal(instanceWords(server()), "One for the organization, released when idle");
  assert.equal(instanceWords(server({ visibility: "user", lifecycle_duration: "conversation" })),
    "One per person, per conversation");
});

test("a gallery review keeps the install's choices and starts a tool new since then off", () => {
  const weather = {
    server_id: "weather", publisher: "platform", name: "Weather", remote: false,
    newest: { version: "w2", auth: "none" as const, tools: [listed("get_daily"), listed("get_alerts"), listed("get_radar")],
      floor: { visibility: "project" as const, lifecycle_duration: "permanent" as const }, choices: [] },
    installed: { version: "w1", instance: { visibility: "user" as const }, tools_off: ["get_alerts"],
      approve: ["get_daily"], follow: "pin", update: { version: "w2", changes: { new: ["get_radar"] } } },
  };
  assert.deepEqual(galleryRows(weather).map((r) => [r.name, r.state, r.rule]), [
    ["get_daily", "offered", "approve"], ["get_alerts", "off", "none"], ["get_radar", "off", "none"]]);
  assert.deepEqual(galleryScope(weather), { visibility: "user", lifecycle_duration: "permanent" });
  assert.equal(instanceWords(galleryScope(weather)), "One per person, kept running");
  assert.deepEqual(galleryRows({ ...weather, installed: null }).map((r) => r.state), ["offered", "offered", "offered"]);
});

test("a package name suggests a server id: its name without an npm scope, fit to the id rule", () => {
  assert.equal(suggestPackageServerId("mcp-server-time"), "mcp_server_time");
  assert.equal(suggestPackageServerId("@scope/server"), "server");
  assert.equal(suggestPackageServerId("@modelcontextprotocol/server-filesystem"), "server_filesystem");
  assert.equal(suggestPackageServerId("Mcp.Server--Fetch"), "mcp_server_fetch");
  assert.equal(suggestPackageServerId("2fa-mcp"), "mcp_2fa_mcp");
  assert.equal(suggestPackageServerId("a-really-long-package-name-for-an-mcp-server"), "a_really_long_package_name_for");
  assert.equal(suggestPackageServerId(""), "");
  assert.equal(suggestPackageServerId("@scope/"), "");
  assert.equal(suggestPackageServerId("x"), "");
  for (const name of ["mcp-server-time", "@scope/server", "2fa-mcp", "a-really-long-package-name-for-an-mcp-server"]) {
    assert.equal(serverIdProblem(suggestPackageServerId(name)), null);
  }
});

test("an image block fills the drawer's form and the form sends it back", () => {
  const empty = imageFormFrom(null);
  assert.deepEqual(empty, {
    imageRef: "", fromPackage: false, pkg: { registry: "npm", name: "", version: "", bin: "" }, command: "",
    argsText: "", envText: "", keyEnv: "", sizeClass: "small",
  });
  const image = {
    ref: "", command: "", package: { registry: "pypi" as const, name: "mcp-server-time", version: "1.0.0", bin: "" },
    args: ["--local-timezone", "UTC"], env: { REGION: "eu", MODE: "a=b" }, key_env: "TIME_KEY", size_class: "medium" as const,
  };
  const form = imageFormFrom(image);
  assert.equal(form.fromPackage, true);
  assert.equal(form.argsText, "--local-timezone\nUTC");
  assert.equal(form.envText, "REGION=eu\nMODE=a=b");
  assert.deepEqual(imageBlockFrom(form), image);
  const typed = { ...form, fromPackage: false, imageRef: " ghcr.io/x/y@sha256:abc ", command: " run " };
  assert.deepEqual(imageBlockFrom(typed), {
    ref: "ghcr.io/x/y@sha256:abc", command: "run", args: ["--local-timezone", "UTC"],
    env: { REGION: "eu", MODE: "a=b" }, key_env: "TIME_KEY", size_class: "medium",
  });
});

test("a review row changes by name; the others stay as they are", () => {
  const rows = reviewRows([listed("list"), listed("delete")]);
  const changed = patchTool(rows, "delete", { rule: "approve", state: "off" });
  assert.deepEqual(changed.map((r) => [r.name, r.state, r.rule]), [["list", "offered", "none"], ["delete", "off", "approve"]]);
  assert.equal(changed[0], rows[0]);
  assert.deepEqual(reviewRows([listed("list")], []).map((r) => r.state), ["offered"]);
});

test("a seat picker offers the classes the plan allows, keeps the one a server runs in, else every class", () => {
  assert.deepEqual(offeredMcpClasses(["small", "medium"]), ["small", "medium"]);
  assert.deepEqual(offeredMcpClasses(["small", "medium"], "large"), ["small", "medium", "large"]);
  assert.deepEqual(offeredMcpClasses(["medium", "small"], "small"), ["small", "medium"]);
  assert.deepEqual(offeredMcpClasses(undefined), [...MCP_SIZE_CLASSES]);
  assert.deepEqual(offeredMcpClasses(null, "large"), [...MCP_SIZE_CLASSES]);
  assert.deepEqual(offeredMcpClasses(["xlarge"]), []);
});

test("an MCP server's People's accounts line names the service each person connects, by its title", () => {
  const github = { name: "GitHub" };
  assert.equal(peopleAccountWords(github, { auth: "none", person_entry: "github" }, { github: "GitHub" }),
    "GitHub, each person's own");
  assert.equal(peopleAccountWords(github, { person_entry: "crm" }, {}), "crm, each person's own");
  assert.equal(peopleAccountWords({ name: "Linear" }, { auth: "oauth" }), "Linear, each person's own sign-in");
  assert.equal(peopleAccountWords({ name: "Fetch" }, { auth: "none" }), "");
});
