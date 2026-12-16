/**
 * Motet - Ops Dashboard - History Size Rules Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Unit tests for the Budgets tab's conversation history card: the
 *     stored default and ceiling shown, a row for each project and agent
 *     that sets its own, what the admin typed checked, and the rest of the
 *     memory policy kept on save.
 *     Run: npx tsx --test src/api/historySizeRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { historySizeForm, historySizeProblem, historySizeUpdate, overrideLabel, type HistorySizeForm } from "./historySizeRules";

const form = (over: Partial<HistorySizeForm> = {}): HistorySizeForm => ({ tokens: "", ceiling: "", rows: [], ...over });
const row = (project: string, agent: string, tokens = "", ceiling = "") => ({ project, agent, tokens, ceiling });

test("an unset default or ceiling shows as empty", () => {
  assert.deepEqual(historySizeForm(undefined), form());
  assert.deepEqual(historySizeForm({ history_tokens: 60000, history_tokens_max: null }), form({ tokens: "60000" }));
});

test("each project, agent and project's agent that sets its own size is a row", () => {
  assert.deepEqual(historySizeForm({
    projects: { staging: { history_tokens: 8000, agents: { "core.default": { history_tokens_max: 20000 } } }, other: {} },
    agents: { "acme.research": { history_tokens: 120000 }, "core.default": { memory: false } },
  }).rows, [row("staging", "", "8000"), row("staging", "core.default", "", "20000"), row("", "acme.research", "120000")]);
});

test("a row is named by what it covers", () => {
  assert.equal(overrideLabel(row("staging", "")), "project staging");
  assert.equal(overrideLabel(row("", "acme.research")), "agent acme.research");
  assert.equal(overrideLabel(row("staging", "acme.research")), "agent acme.research in project staging");
});

test("what the admin typed is checked before it is sent", () => {
  assert.equal(historySizeProblem(form()), null);
  assert.equal(historySizeProblem(form({ tokens: "60,000", ceiling: "200000" })), null);
  assert.match(historySizeProblem(form({ tokens: "1000" })) ?? "", /^History size must/);
  assert.match(historySizeProblem(form({ tokens: "abc" })) ?? "", /^History size must/);
  assert.match(historySizeProblem(form({ ceiling: "3000000" })) ?? "", /^Ceiling must/);
  assert.match(historySizeProblem(form({ tokens: "90000", ceiling: "50000" })) ?? "", /above the ceiling/);
});

test("each row is checked and named in what is wrong with it", () => {
  assert.equal(historySizeProblem(form({ rows: [row("staging", "", "8000"), row("", "acme.research", "", "50,000")] })), null);
  assert.match(historySizeProblem(form({ rows: [row("", "", "8000")] })) ?? "", /Choose a project, an agent or both/);
  assert.match(historySizeProblem(form({ rows: [row("staging", "")] })) ?? "", /Give project staging a history size or a ceiling/);
  assert.match(historySizeProblem(form({ rows: [row("staging", "", "12")] })) ?? "", /History size of project staging must/);
  assert.match(historySizeProblem(form({ rows: [row("", "a.b", "", "x")] })) ?? "", /Ceiling of agent a\.b must/);
  assert.match(historySizeProblem(form({ rows: [row("staging", "a.b", "9000", "8000")] })) ?? "",
    /History size of agent a\.b in project staging must not be above its ceiling/);
  assert.match(historySizeProblem(form({ rows: [row("staging", "", "8000"), row(" staging ", "", "9000")] })) ?? "",
    /two rows for project staging/);
});

test("the save keeps the rest of the policy and removes an emptied field", () => {
  const policy = { extraction: false, history_tokens: 40000, history_tokens_max: 100000,
                   projects: { staging: { memory: false, history_tokens: 8000 } } };
  assert.deepEqual(historySizeUpdate(policy, form({ tokens: "60_000", rows: [row("staging", "", "8000")] })),
    { extraction: false, history_tokens: 60000, projects: { staging: { memory: false, history_tokens: 8000 } } });
  assert.deepEqual(historySizeUpdate(undefined, form()), {});
  // The stored policy is not changed in place.
  assert.equal(policy.history_tokens, 40000);
});

test("rows are written where the policy reads them, and a row taken out removes only its history fields", () => {
  const policy = {
    memory: true,
    projects: {
      staging: { memory: false, history_tokens: 8000, agents: { "core.default": { history_tokens_max: 20000 } } },
      old: { history_tokens: 5000 },
    },
    agents: { "acme.research": { history_tokens: 120000, extraction: false }, "acme.gone": { history_tokens_max: 9000 } },
  };
  const saved = historySizeUpdate(policy, form({ rows: [
    row("staging", "acme.research", "30000", "40000"),
    row("", "acme.research", "", "150000"),
    row("live", "", "50000"),
  ] }));
  assert.deepEqual(saved, {
    memory: true,
    projects: {
      // staging keeps its other setting, loses its own size and its agent's ceiling, and gains one agent.
      staging: { memory: false, agents: { "acme.research": { history_tokens: 30000, history_tokens_max: 40000 } } },
      live: { history_tokens: 50000 },
    },
    agents: { "acme.research": { extraction: false, history_tokens_max: 150000 } },
  });
  // A form built from what was saved saves the same document.
  assert.deepEqual(historySizeUpdate(saved, historySizeForm(saved)), saved);
});

test("taking every row out leaves no empty entries behind", () => {
  const policy = { projects: { staging: { agents: { a: { history_tokens: 9000 } } } }, agents: { b: { history_tokens_max: 9000 } } };
  assert.deepEqual(historySizeUpdate(policy, form()), {});
});

test("an entry the API returns with every other field unset is taken out with its row", () => {
  // GET /api/v1/memories/policy returns an unset field as null and a project's maps as {}.
  const unset = { memory: null, extraction: null, kinds: null, retention_days: null };
  const policy = {
    ...unset,
    projects: {
      default: { ...unset, history_tokens: 40000, agents: {}, bundles: {} },
      staging: { ...unset, retention_days: 30, history_tokens: 8000, agents: { a: { ...unset, history_tokens: 9000 } }, bundles: {} },
    },
    agents: { "core.default": { ...unset, history_tokens: 30000, history_tokens_max: 35000 } },
    bundles: {},
  };
  assert.deepEqual(historySizeUpdate(policy, form()), {
    ...unset,
    // staging keeps the one thing it sets; default and the agent set nothing and are gone.
    projects: { staging: { ...unset, retention_days: 30, bundles: {} } },
    bundles: {},
  });
});
