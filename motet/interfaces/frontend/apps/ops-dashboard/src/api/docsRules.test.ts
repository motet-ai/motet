/**
 * Motet - Ops Dashboard - Documentation page rule tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-10
 *
 * Description:
 *     Unit tests for Manage › Documentation's helpers: heading ids by the
 *     docs site's rule, which page and section a link opens, and where
 *     screenshots and repository links point.
 *     Run: npx tsx --test src/api/docsRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  docLinkTarget,
  headingIds,
  headingSlug,
  leavesManage,
  normalizeDocId,
  withDocAssets,
} from "./docsRules";

const HERE = "http://localhost:8000/manage/acme/developer-docs/model-keys";

test("a heading's id follows the docs site's rule", () => {
  assert.equal(headingSlug("Find your way in"), "find-your-way-in");
  assert.equal(headingSlug("What `core.docs_read` returns"), "what-coredocs_read-returns");
  assert.equal(headingSlug("Budgets & alerts"), "budgets--alerts");
  assert.equal(headingSlug("GET /api/v1/providers/policy"), "get-apiv1providerspolicy");
  assert.equal(headingSlug("Request ... timed out after <n> seconds"), "request--timed-out-after--seconds");
  assert.equal(headingSlug("  Über-große Seats  "), "über-große-seats");
});

test("a repeated heading is numbered, and an empty one still gets an id", () => {
  assert.deepEqual(headingIds(["Setup", "Limits", "Setup", "Setup"]), ["setup", "limits", "setup_1", "setup_2"]);
  assert.deepEqual(headingIds(["???", "!!!"]), ["_1", "_2"]);
});

test("a URL segment names a page with or without .md, and README is home", () => {
  assert.equal(normalizeDocId("mcp-integration.md"), "mcp-integration");
  assert.equal(normalizeDocId("README.md"), "home");
  assert.equal(normalizeDocId(undefined), undefined);
});

test("a link to a page opens that page and keeps its section", () => {
  assert.deepEqual(docLinkTarget("spend-and-budgets.md", HERE), { id: "spend-and-budgets", hash: "" });
  assert.deepEqual(docLinkTarget("spend-and-budgets.md#set-a-budget", HERE), { id: "spend-and-budgets", hash: "#set-a-budget" });
  assert.deepEqual(docLinkTarget("README.md", HERE), { id: "home", hash: "" });
});

test("a section of this page, mail and other sites are not page links", () => {
  assert.equal(docLinkTarget("#set-a-budget", HERE), undefined);
  assert.equal(docLinkTarget("mailto:support@example.com", HERE), undefined);
  assert.equal(docLinkTarget(null, HERE), undefined);
  // A repository folder whose name could be a page id is not a page.
  assert.equal(docLinkTarget("https://github.com/motet-ai/motet/tree/v0.5.0/motet-sdk/examples/bundles/home", HERE), undefined);
  assert.equal(docLinkTarget("../images/manage-people.png", HERE), undefined);
});

test("only a link to another site leaves Manage", () => {
  assert.equal(leavesManage("https://github.com/motet-ai/motet", HERE), true);
  assert.equal(leavesManage("spend-and-budgets.md", HERE), false);
  assert.equal(leavesManage("#top", HERE), false);
  assert.equal(leavesManage("mailto:support@example.com", HERE), false);
});

test("a screenshot is fetched from the API", () => {
  assert.equal(
    withDocAssets("![People](../images/manage-people.png)", "0.5.0"),
    "![People](/api/v1/developer-docs/images/manage-people.png)",
  );
  // With no version known, a screenshot still loads.
  assert.equal(withDocAssets("![x](../images/a.png)", undefined), "![x](/api/v1/developer-docs/images/a.png)");
});

test("a file or folder of the repository opens at the release's tag", () => {
  assert.equal(
    withDocAssets("[hello-world](../../motet-sdk/examples/bundles/hello-world/)", "0.5.0"),
    "[hello-world](https://github.com/motet-ai/motet/tree/v0.5.0/motet-sdk/examples/bundles/hello-world)",
  );
  assert.equal(
    withDocAssets("[the manifest](../../motet-sdk/examples/bundles/hello-world/bundle.yaml#L3)", "0.5.0"),
    "[the manifest](https://github.com/motet-ai/motet/blob/v0.5.0/motet-sdk/examples/bundles/hello-world/bundle.yaml#L3)",
  );
  assert.equal(withDocAssets("[x](../../LICENSE)", undefined), "[x](../../LICENSE)");
});

test("links between pages, to the web and out of the repository are left as written", () => {
  const text = [
    "[Budgets](spend-and-budgets.md#set-a-budget)",
    "[All pages](./README.md)",
    "[Site](https://motet.dev/docs)",
    "[API](/api/v1/docs)",
    "[Mail](mailto:support@example.com)",
    "[Up](../../../elsewhere/file.md)",
  ].join("\n");
  assert.equal(withDocAssets(text, "0.5.0"), text);
});
