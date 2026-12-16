/**
 * Motet - Ops Dashboard - Search inside a case tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     Unit tests for the Search dialog's rules on Manage › Cases: who may
 *     search under a case, the query's checks and body, the scope a result
 *     opens in, the results as rows (best first, pages and days in order)
 *     and what was found in words.
 *     Run: npx tsx --test src/api/caseSearchRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  CASE_SEARCH_QUERY_MAX,
  canSearchCase,
  caseSearchBody,
  caseSearchProblem,
  caseSearchRows,
  caseSearchScope,
  caseSearchSummary,
  pagesText,
  type CaseSearchResponse,
} from "./caseSearchRules";

function aResponse(patch: Partial<CaseSearchResponse> = {}): CaseSearchResponse {
  return {
    case_id: "case-1",
    kind: "files",
    query: "contract",
    people_searched: ["ada", "bob"],
    files: [],
    conversations: [],
    truncated: false,
    principals: {},
    ...patch,
  };
}

test("only the holder searches, while the case is open and the setting is not off", () => {
  assert.equal(canSearchCase({ open: true, yours: true }, "with_reason"), true);
  assert.equal(canSearchCase({ open: true, yours: false }, "with_reason"), false);
  assert.equal(canSearchCase({ open: false, yours: true }, "with_reason"), false);
  assert.equal(canSearchCase({ open: true, yours: true }, "off"), false);
});

test("a query needs words, at most the API's length, and is sent with its spaces collapsed", () => {
  assert.equal(caseSearchProblem("   "), "Type what to search for");
  assert.match(caseSearchProblem("x".repeat(CASE_SEARCH_QUERY_MAX + 1)) ?? "", /At most/);
  assert.equal(caseSearchProblem("the  Northwind contract"), null);
  assert.deepEqual(caseSearchBody("  the  Northwind\ncontract ", "conversations"), {
    query: "the Northwind contract",
    kind: "conversations",
  });
});

test("a result opens in a project case's own project, else the page's", () => {
  const scope = { tenantId: "acme", projectId: "default" };
  assert.deepEqual(caseSearchScope({ project_id: "research" }, scope), { tenantId: "acme", projectId: "research" });
  assert.deepEqual(caseSearchScope({ project_id: null }, scope), scope);
});

test("results become rows, best match first, with pages ascending and days newest first", () => {
  const rows = caseSearchRows(
    aResponse({
      files: [
        { artifact_id: "a1", file: "contract.pdf", owner_id: "ada", pages: [7, 2], score: 0.4 },
        { artifact_id: "a2", file: "notes.txt", owner_id: "bob", pages: [], score: 0.9 },
      ],
      conversations: [
        { conversation_id: "c1", owner_id: "ada", dates: ["2026-10-01", "2026-10-12", "2026-10-01"], score: 0.6 },
      ],
    }),
  );
  assert.deepEqual(rows.map((r) => r.key), ["file:a2", "conversation:c1", "file:a1"]);
  assert.deepEqual(rows[2].pages, [2, 7]);
  assert.equal(rows[2].name, "contract.pdf");
  assert.deepEqual(rows[1].dates, ["2026-10-12", "2026-10-01"]);
  assert.equal(rows[1].name, "");
  assert.equal(rows[1].ownerId, "ada");
});

test("pages read in words", () => {
  assert.equal(pagesText([]), "");
  assert.equal(pagesText([3]), "Page 3");
  assert.equal(pagesText([1, 3, 7]), "Pages 1, 3 and 7");
  assert.equal(pagesText([1, 2, 3, 4, 5, 6, 7, 8]), "Pages 1, 2, 3, 4, 5, 6 and 2 more");
});

test("what was found reads in words, with how many people were searched", () => {
  assert.equal(caseSearchSummary(aResponse()), "Nothing matched in the 2 people searched.");
  assert.equal(
    caseSearchSummary(
      aResponse({
        files: [
          { artifact_id: "a1", file: "x", owner_id: "ada", pages: [], score: 1 },
          { artifact_id: "a2", file: "y", owner_id: "ada", pages: [], score: 1 },
        ],
      }),
    ),
    "2 files matched, from 1 of 2 people searched.",
  );
  assert.equal(
    caseSearchSummary(
      aResponse({
        kind: "conversations",
        people_searched: ["ada"],
        conversations: [{ conversation_id: "c1", owner_id: "ada", dates: [], score: 1 }],
      }),
    ),
    "1 conversation matched, from 1 of 1 person searched.",
  );
});
