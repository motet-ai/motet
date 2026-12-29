/**
 * Motet - Ops Dashboard - Bundle type, namespace and publisher rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     "What it reaches" in labeled lines: people's accounts (each service
 *     once, its level, the publisher's reason), the network as hosts or in
 *     words, and a workspace's size and seat budget.
 *     A bundle reads as the organization's own, the platform's or a third
 *     party's; each type has its color; the Namespaces table lists each
 *     namespace once with its bundles under it. An uninstall's dependents
 *     are the installed packages that depend on it, directly or not; an
 *     install adds the missing dependencies from the same publisher. A
 *     hosted version shows its SDK and interface version, "-" for one
 *     not recorded. A skills bundle's credential has one install line: a
 *     bundle secret's, or a person's own Lockbox entry's with its level.
 *     Run: npx tsx --test src/api/bundleRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  bundleTypeColor, credentialLine, entryScopesLines, entryTitle, dependenciesToInstall, dependentsOf, levelPill,
  networkLine, peopleAccounts, publishedWith, publishFor, publishTargeting, installedIn, undeployOf, mcpInstanceCommitment, namespaceTableRows, publisherName, publisherSource,
  runtimeDetail, seatsCommitment, workspaceLine,
} from "./bundleRules";

test("a bundle is the organization's own, the platform's, or a third party's", () => {
  assert.equal(publisherSource("acme", "acme").kind, "own");
  assert.equal(publisherSource("ACME", "acme").kind, "own");
  assert.equal(publisherSource("platform", "acme").kind, "platform");
  assert.equal(publisherSource("platform", null).kind, "platform");
  const vendor = publisherSource("vendor", "acme");
  assert.equal(vendor.kind, "third_party");
  assert.equal(vendor.label, "third party");
  assert.match(vendor.hint, /vendor/);
});

test("with no organization in view, a tenant's bundle is an organization's", () => {
  assert.equal(publisherSource("acme", null).kind, "organization");
  assert.equal(publisherSource("acme", "").kind, "organization");
});

test("each type has the color its parts have in a catalog; unknown or none is plain", () => {
  assert.equal(bundleTypeColor("tools"), "green");
  assert.equal(bundleTypeColor("skills"), "magenta");
  assert.equal(bundleTypeColor("MCP"), "cyan");
  assert.equal(bundleTypeColor("app"), "geekblue");
  assert.equal(bundleTypeColor(""), "default");
  assert.equal(bundleTypeColor(undefined), "default");
  assert.equal(bundleTypeColor("widget"), "default");
});

test("namespaces sort by name, bundles by id, and the namespace spans its bundles", () => {
  const rows = namespaceTableRows([
    {
      namespace: "sales",
      publishers: ["vendor"],
      bundles: [
        { bundle_id: "sales-tools", type: "tools", publisher: "vendor", bundle_version: "b2" },
        { bundle_id: "sales-app", type: "app", publisher: "vendor", bundle_version: "b1" },
      ],
    },
    {
      namespace: "acme",
      publishers: ["acme"],
      bundles: [{ bundle_id: "acme-skills", type: "skills", publisher: "acme", bundle_version: "c1" }],
    },
  ]);
  assert.deepEqual(
    rows.map((r) => [r.namespace, r.bundle_id, r.namespaceRowSpan]),
    [
      ["acme", "acme-skills", 1],
      ["sales", "sales-app", 2],
      ["sales", "sales-tools", 0],
    ],
  );
  assert.equal(new Set(rows.map((r) => r.key)).size, rows.length);
  assert.deepEqual(rows[1].publishers, ["vendor"]);
});

test("no namespaces is no rows; a namespace without bundles still shows", () => {
  assert.deepEqual(namespaceTableRows(undefined), []);
  assert.deepEqual(namespaceTableRows([]), []);
  const rows = namespaceTableRows([{ namespace: "empty", publishers: [], bundles: [] }]);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].namespaceRowSpan, 1);
  assert.equal(rows[0].bundle_id, "");
});

test("a seat choice says what it commits", () => {
  assert.equal(seatsCommitment("large", 2), "up to 2 seats of 2 GiB while it runs");
  assert.equal(seatsCommitment("medium", null), "a seat of 1 GiB while it runs");
  assert.equal(seatsCommitment("unknown", 1), "");
  assert.equal(mcpInstanceCommitment("small", "conversation"), "a seat of 512 MiB per active conversation, counted in your seat budget");
  assert.equal(mcpInstanceCommitment("large", "idle_timeout"), "a seat of 2 GiB per running instance, counted in your seat budget");
});

test("an uninstall's dependents are the installed packages that depend on it, directly or not", () => {
  const installed = [
    { bundle_id: "shop", depends_on: ["shop-tools"] },
    { bundle_id: "shop-tools", depends_on: ["shop"] },
    { bundle_id: "report", depends_on: ["shop"] },
    { bundle_id: "crm", depends_on: null },
  ];
  assert.deepEqual(dependentsOf("shop-tools", installed), ["report", "shop"]);
  assert.deepEqual(dependentsOf("report", installed), []);
  assert.deepEqual(dependentsOf("crm", installed), []);
});

test("an install adds each missing dependency from the same publisher, at its newest listed version", () => {
  const version = (bundle_version: string, depends_on: string[] = [], type = "tools") =>
    ({ bundle_version, manifest_version: "", published_at: 0, published_by: "", available_to: [], hosted: false, depends_on, type });
  const row = (bundle_id: string, publisher: string, versions: ReturnType<typeof version>[]) =>
    ({ bundle_id, publisher, versions, installed: null, type: versions[0]?.type });
  const packages = [
    row("shop-tools", "platform", [version("t2", ["shop", "shop-data"]), version("t1", ["shop"])]),
    row("shop-tools", "vendor", [version("v1")]),
    row("shop-data", "platform", [version("d1", [], "skills")]),
    row("geo", "a", [version("g1")]),
    row("geo", "b", [version("g1")]),
    row("crm", "platform", [version("m1", [], "mcp")]),
  ];
  const plan = dependenciesToInstall("shop", ["shop-tools", "geo", "crm", "nowhere"], ["report"], packages, "platform");
  assert.deepEqual(plan.map((d) => [d.bundle_id, d.publisher, d.version?.bundle_version ?? null, d.problem ?? ""]), [
    ["shop-tools", "platform", "t2", ""],
    ["geo", "", null, "offered by a, b: install it first, naming the publisher"],
    ["crm", "platform", "m1", "an MCP server: add it from MCP servers first"],
    ["nowhere", "", null, "no publisher offers it"],
    ["shop-data", "platform", "d1", ""],
  ]);
  // Nothing to add once the organization runs it.
  assert.deepEqual(dependenciesToInstall("shop", ["shop-tools"], ["shop-tools"], packages, "platform"), []);
});

test("a version says what its publisher held of each dependency when it was published", () => {
  assert.equal(publishedWith(null), "");
  assert.equal(publishedWith({}), "");
  assert.equal(publishedWith({
    "shop-tools": { publisher: "platform", bundle_version: "9c1e00000000aaaa", manifest_version: "0.5.0" },
    geo: { publisher: "vendor", bundle_version: "abcdef1234567890", manifest_version: "" },
    crm: { publisher: "", bundle_version: "", manifest_version: "" },
  }), "shop-tools 0.5.0, geo abcdef123456, crm (none held)");
});

test("the platform's packages read as Motet's; any other publisher by its id", () => {
  assert.equal(publisherName("platform"), "Motet");
  assert.equal(publisherName("Platform "), "Motet");
  assert.equal(publisherName("vendor"), "vendor");
  assert.equal(publisherName(null), "");
});

test("a hosted version shows its SDK and interface version, and never guesses one not recorded", () => {
  assert.equal(runtimeDetail({ runtime: "node26", sdk_version: "0.1.1", interface_version: 1 }), "SDK 0.1.1 · interface 1");
  assert.equal(runtimeDetail({ runtime: "python3.11", sdk_version: null, interface_version: null }), "SDK - · interface -");
  assert.equal(runtimeDetail({ runtime: "python3.11" }), "SDK - · interface -");
  assert.equal(runtimeDetail({ runtime: null, sdk_version: "0.9.0", interface_version: 1 }), "");
});

test("a credential's install line says whose value goes where, and at what level for a person's entry", () => {
  const deepl = { name: "deepl", host: "api.deepl.com", header: "Authorization", scheme: "DeepL-Auth-Key", text: "" };
  assert.deepEqual(credentialLine(deepl), {
    text: "Its skills call api.deepl.com with your secret deepl (in Authorization); the scripts never see it", wide: false,
  });
  const github = {
    name: "github", entry: "github", title: "GitHub", from: "person" as const, access: "read" as const, text: "",
    hosts: ["api.github.com", "uploads.github.com", "github.com", "codeload.github.com"],
    rule_hosts: ["api.github.com", "uploads.github.com", "github.com"],
  };
  // To read: not flagged. The hosts named are the ones the credential goes to.
  assert.deepEqual(credentialLine(github), {
    text: "Its skills call api.github.com, uploads.github.com and github.com as each person, with their own GitHub entry, "
      + "to read; each person allows it once; the scripts never see it",
    wide: false,
  });
  // To read and change is flagged, names the hosts the credential adds, and quotes the publisher's note as theirs.
  const write = credentialLine({
    ...github, access: "write", adds_hosts: ["api.github.com", "codeload.github.com"], description: " To open pull requests ",
  });
  assert.equal(write.wide, true);
  assert.equal(write.text,
    "Its skills call api.github.com, uploads.github.com and github.com as each person, with their own GitHub entry, "
    + "to read and change; each person allows it once; the scripts never see it. "
    + "It adds api.github.com and codeload.github.com to what its skills reach. "
    + 'Its publisher says: "To open pull requests"');
  // A level the screen does not know is read as the wider one; a service with no title by its id.
  const odd = credentialLine({ ...github, title: undefined, access: "admin" as unknown as "write", rule_hosts: ["github.com"] });
  assert.equal(odd.wide, true);
  assert.match(odd.text, /^Its skills call github\.com as each person, with their own github entry, to read and change;/);
});

test("a skills bundle's secret delivered inside the sandbox says its scripts receive it, and is flagged", () => {
  const env = {
    name: "db_password", delivery: "env" as const, env: "PGPASSWORD", receives_secret: true as const, text: "",
  };
  assert.deepEqual(credentialLine(env), {
    text: "Its skills' scripts receive your secret db_password, in $PGPASSWORD, for each command they run",
    wide: false, holdsSecret: true,
  });
  const file = credentialLine({
    name: "gcp_sa", delivery: "file", path_env: "GOOGLE_APPLICATION_CREDENTIALS", receives_secret: true, text: "",
    description: " The service account the reports read BigQuery as ",
  });
  assert.equal(file.holdsSecret, true);
  assert.equal(file.text,
    "Its skills' scripts receive your secret gcp_sa, as a file whose path is in $GOOGLE_APPLICATION_CREDENTIALS, "
    + 'for each command they run. Its publisher says: "The service account the reports read BigQuery as"');
});

test("a tools bundle's install screen names the scopes each entry's sign-in has to hold", () => {
  assert.deepEqual(entryScopesLines(undefined), []);
  assert.deepEqual(entryScopesLines({ github: [] }), []);
  assert.deepEqual(entryScopesLines({ google_workspace: ["gmail.send", "drive.file"] }), [
    "Needs each person's google_workspace sign-in to grant gmail.send and drive.file; a person whose sign-in lacks one "
      + "is asked to reconnect",
  ]);
  // The service's title, as the server gives it for the organization; its id only when there is none.
  assert.deepEqual(entryScopesLines({ google_workspace: ["gmail.send"] }, { google_workspace: "Google Workspace" }), [
    "Needs each person's Google Workspace sign-in to grant gmail.send; a person whose sign-in lacks one is asked to "
      + "reconnect",
  ]);
  assert.equal(entryTitle("github", { github: " " }), "github");
});

test("What it reaches lists people's accounts: each service once, its level, the publisher's reason", () => {
  const github = {
    name: "github", entry: "github", title: "GitHub", from: "person" as const, access: "write" as const, text: "",
    hosts: ["api.github.com"], rule_hosts: ["api.github.com"], description: " To open pull requests ",
  };
  const deepl = { name: "deepl", host: "api.deepl.com", header: "Authorization", scheme: "Bearer", text: "" };
  assert.deepEqual(peopleAccounts({ entries: ["github", "linear"], entry_titles: { linear: "Linear" } },
    { credentials: [github, deepl] }), [
    { entry: "github", title: "GitHub", access: "write", reason: "To open pull requests", codeSeesToken: false },
    { entry: "linear", title: "Linear", access: null, reason: "", codeSeesToken: true },
  ]);
  // A level the screen does not know reads as the wider one.
  assert.equal(peopleAccounts(null, { credentials: [{ ...github, access: "admin" as unknown as "read" }] })[0].access, "write");
  assert.deepEqual(peopleAccounts(undefined, undefined), []);
  assert.equal(levelPill("read"), "Read only");
  assert.equal(levelPill("write"), "Read and write");
});

test("What it reaches says the network as hosts or in words, and a workspace's size and seat budget", () => {
  assert.deepEqual(networkLine({ mode: "hosts", hosts: ["api.github.com", "github.com"] }),
    { hosts: ["api.github.com", "github.com"], words: "", open: false });
  assert.deepEqual(networkLine({ mode: "none", hosts: [] }), { hosts: [], words: "No network", open: false });
  assert.deepEqual(networkLine({ mode: "open", hosts: [] }), { hosts: [], words: "The internet", open: true });
  assert.equal(networkLine(null), null);
  assert.equal(workspaceLine({ size_class: "medium", text: "1 GiB memory, 2 vCPUs, 5 GiB disk" }),
    "Medium: 1 GiB memory, 2 vCPUs, 5 GiB disk. Counts in your seat budget while it runs.");
  assert.equal(workspaceLine(null), "");
});

test("a publish is for the organization in scope, and for every one only when a platform admin has them all in scope", () => {
  assert.deepEqual(publishTargeting("acme", true), { tenant_ids: ["acme"] });
  assert.deepEqual(publishTargeting(null, true), { tenant_ids: ["*"] });
  assert.equal(publishTargeting(null, false), undefined);
  assert.equal(publishFor("acme", false), " for acme");
  assert.equal(publishFor(null, true), " for every organization");
  assert.equal(publishFor(null, false), "");
});

test("Undeploy acts on the organization in scope, or on the row's own when every one is in scope", () => {
  const acme = { bundle_id: "weather", tenant_id: "acme", publisher: "platform", shared: false };
  const shared = { bundle_id: "weather", tenant_id: "platform", publisher: "platform", shared: true };
  assert.deepEqual([installedIn(acme), installedIn(shared), installedIn({ ...shared, shared: false })],
    ["acme", "Every organization", "platform"]);
  assert.deepEqual(undeployOf(acme, null, true), { tenantId: "acme", publisher: "",
    question: 'Remove bundle "weather" from acme? Other organizations keep theirs.' });
  // An organization's copy of a shared install is that organization's row.
  assert.equal(undeployOf({ ...acme, shared: true }, null, true)?.tenantId, "acme");
  assert.deepEqual(undeployOf(shared, null, true), { tenantId: null, publisher: "platform",
    question: 'Remove bundle "weather" from every organization?' });
  assert.equal(undeployOf({ bundle_id: "weather", shared: true }, "acme", true)?.tenantId, "acme");
  assert.match(undeployOf({ bundle_id: "weather" }, null, false)?.question ?? "", /from your organization/);
  // Never a silent "every organization" for a row that does not say whose it is.
  assert.equal(undeployOf({ bundle_id: "weather" }, null, true), null);
});
