/**
 * Motet - Chat Explorer - Workspaces wording tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     How each workspace is named in the dialog and how its use and its end
 *     read. A person's own workspace reads its end with its days. Keep
 *     running offers each choice held to the organization's cap and reads
 *     its end as a time. A keep-awake that ended reads as one line.
 *     Run: npx tsx --test src/api/workspaces.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  endedKey, endedLine, keepRunningChoices, keptRunningText, lifeText, ownLifeText, ownWorkspaceLabel, usageText,
  workspaceLabel,
} from "./workspaces";

test("a keep-awake that ended reads as one line with its time, a skill's naming the skill", () => {
  const now = new Date(2026, 10, 23, 19, 0);
  const at = (h: number, m: number) => new Date(2026, 10, 23, h, m).getTime() / 1000;
  const line = (kind: string, skill = "") => endedLine({ kind, ended_at: at(15, 12), skill_name: skill }, now);
  assert.match(line("finished"), /^Your job finished at 3:12.*PM\.$/);
  assert.match(line("time_chosen"), /^Keep running ended at 3:12.*PM \(the time you chose\); the job pauses once your organization is idle\.$/);
  assert.match(line("cap_reached"), /\(your organization's limit\)/);
  assert.match(line("stopped_by_person"), /^You stopped Keep running at 3:12/);
  assert.match(line("stopped_by_admin"), /^An admin stopped Keep running/);
  assert.match(line("organization"), /^Your organization ended Keep running/);
  assert.match(line("something new"), /^Keep running ended at 3:12/);
  assert.match(line("finished", "pdf"), /^Skill pdf: Your job finished/);
  const yesterday = endedLine({ kind: "finished", ended_at: at(15, 12) - 86400, skill_name: "" }, now);
  assert.match(yesterday, /3:12.*PM on /);
  assert.doesNotMatch(line("finished"), / on /);
  assert.equal(endedKey({ seat_id: "workspace_1", ended_at: 1793073600.4 }),
    "chat_explorer_keep_awake_ended:workspace_1:1793073600");
});

test("the conversation's own workspace and a skill's are named apart", () => {
  assert.equal(workspaceLabel({ kind: "conversation", bundle_id: "", skill_name: "" }), "The agent's own code");
  assert.equal(workspaceLabel({ kind: "skill", bundle_id: "acme", skill_name: "pdf" }), "Skill pdf (acme)");
  assert.equal(workspaceLabel({ kind: "skill", bundle_id: "", skill_name: "notes" }), "Skill notes");
});

test("use reads as used of its limit, and nothing before the first call", () => {
  assert.equal(usageText({ used_bytes: 1288490189, limit_bytes: 5 * 2 ** 30 }), "1.2 GB of 5 GB used");
  assert.equal(usageText({ used_bytes: 300 << 20, limit_bytes: 2 * 2 ** 30 }), "300 MB of 2 GB used");
  assert.equal(usageText({ used_bytes: null, limit_bytes: null }), null);
});

test("a running workspace parks when idle and a parked one names the day it is deleted", () => {
  assert.equal(lifeText({ retires_at: null }), "Parks when idle");
  const retires = Date.UTC(2026, 10, 8, 12) / 1000;
  assert.equal(lifeText({ retires_at: retires }, "en-GB"), "Deleted on 8 Nov if unused");
});

test("a person's own workspace says when it goes and after how many days", () => {
  const at = Date.UTC(2027, 0, 31, 12) / 1000;
  assert.equal(ownLifeText({ retires_at: at, retire_after_days: 90 }, "en-GB"), "Deleted on 31 Jan if unused (90 days)");
  assert.equal(ownLifeText({ retires_at: at, retire_after_days: 1 }, "en-GB"), "Deleted on 31 Jan if unused (1 day)");
  assert.equal(ownWorkspaceLabel({ name: null }), "Unnamed workspace");
  assert.equal(ownWorkspaceLabel({ name: "my-app" }), "my-app");
});

test("keep running offers 1, 4 and 8 hours and until it finishes, each held to the cap", () => {
  assert.deepEqual(keepRunningChoices({ cap_seconds: 8 * 3600 }), [
    { choice: "1h", label: "1 hour" },
    { choice: "4h", label: "4 hours" },
    { choice: "8h", label: "8 hours" },
    { choice: "until_finished", label: "Until it finishes (at most 8 hours)" },
  ]);
  // A cap of 2 hours cuts 4 and 8 hours to the cap, offered once.
  assert.deepEqual(keepRunningChoices({ cap_seconds: 2 * 3600 }).map((c) => c.label),
                   ["1 hour", "2 hours", "Until it finishes (at most 2 hours)"]);
});

test("a workspace kept running reads until its time, and names the day when it is not today", () => {
  const now = new Date(2026, 10, 23, 12, 0);
  assert.match(keptRunningText(new Date(2026, 10, 23, 16, 30).getTime() / 1000, now, "en-US"),
               /^Kept running until 4:30\sPM$/);
  assert.match(keptRunningText(new Date(2026, 10, 24, 9, 5).getTime() / 1000, now, "en-US"),
               /^Kept running until 9:05\sAM on /);
});
