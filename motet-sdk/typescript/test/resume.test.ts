// Motet TypeScript SDK - resume check tests.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { test } from "node:test";

import { isControlError } from "../src/errors.ts";
import { command } from "../src/registry.ts";
import { ResumeCheckError, runResumeCheck } from "../src/testing.ts";
import { z } from "zod";

let fetched = 0;
const fetchPage = command({ name: "resume_fetch", description: "Fetch a page.", input: z.object({ url: z.string() }) },
  async (data) => { fetched += 1; return { text: `page ${data.url}` }; });

const research = command({ name: "resume_research", description: "Fetch two pages, one wait each.", resumable: true,
  input: z.object({ topic: z.string() }) },
  async (data, motet) => {
    const first = await motet.do<{ text: string }>(fetchPage, { url: `${data.topic}/1` }, { suspend: true });
    if (!(await motet.replaying())) await motet.state.set("note", first.text);
    const [second] = await motet.join([[fetchPage, { url: `${data.topic}/2` }]], { suspend: true });
    return { pages: [first.text, (second as { text: string }).text] };
  });

test("each suspended wait re-enters the body, and every child runs once", async () => {
  fetched = 0;
  const report = await runResumeCheck(research, { topic: "t" });
  assert.equal(report.resume_count, 2);
  assert.equal(report.journal_entries, 2);
  assert.equal(report.child_executions, 2);
  assert.equal(fetched, 2);
  assert.deepEqual(report.result, { pages: ["page t/1", "page t/2"] });
});

test("stubs stand in for children", async () => {
  const report = await runResumeCheck(research, { topic: "t" }, { commands: { resume_fetch: () => ({ text: "stub" }) } });
  assert.deepEqual(report.result, { pages: ["stub", "stub"] });
});

let flip = false;
const unstable = command({ name: "resume_unstable", description: "Calls in another order on re-entry.", resumable: true,
  input: z.object({}) },
  async (_data, motet) => {
    flip = !flip;
    await motet.do(flip ? fetchPage : "other", { url: "x" }, { suspend: true });
    return {};
  });

test("a re-entry that calls in another order fails", async () => {
  await assert.rejects(runResumeCheck(unstable, {}, { commands: { other: () => ({}) } }),
    (e: unknown) => e instanceof ResumeCheckError && /journal mismatch at call #0/.test((e as Error).message));
});

const swallows = command({ name: "resume_swallows", description: "Catches the suspension.", resumable: true,
  input: z.object({}) },
  async (_data, motet) => {
    try {
      await motet.do(fetchPage, { url: "x" }, { suspend: true });
    } catch {
      return { gave_up: true };
    }
    return {};
  });

const rethrows = command({ name: "resume_rethrows", description: "Rethrows the suspension.", resumable: true,
  input: z.object({}) },
  async (_data, motet) => {
    try {
      return await motet.do(fetchPage, { url: "x" }, { suspend: true });
    } catch (e) {
      if (isControlError(e)) throw e;
      return { gave_up: true };
    }
  });

test("a catch that swallows the suspension fails; one that rethrows it passes", async () => {
  await assert.rejects(runResumeCheck(swallows, {}),
    (e: unknown) => e instanceof ResumeCheckError && /swallowed CallSuspended/.test((e as Error).message));
  assert.deepEqual((await runResumeCheck(rethrows, {})).result, { text: "page x" });
});

const notResumable = command({ name: "resume_not_resumable", description: "Suspends without resumable.",
  input: z.object({}) },
  async (_data, motet) => motet.do(fetchPage, { url: "x" }, { suspend: true }));

test("a command that suspends must be resumable", async () => {
  await assert.rejects(runResumeCheck(notResumable, {}), /not resumable/);
});
