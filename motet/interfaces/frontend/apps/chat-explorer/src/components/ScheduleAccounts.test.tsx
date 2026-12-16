/**
 * Motet - Chat Explorer - Schedule Accounts tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What a schedule's row under Automations draws for each account the
 *     schedule listing sends: the words and the buttons offered. A run
 *     that was refused an account offers the thread card's two buttons,
 *     read only and read and write. A use the organization does not
 *     allow says so and offers no button. The wording is tested in
 *     ``@motet/client`` (``lockboxRules.test.ts``); this asserts its
 *     exported constants and functions, not copies of the words.
 *
 * Dependencies:
 *     - node:test, react-dom/server: a static render, no browser
 *     - ./ScheduleAccounts
 *
 * Usage:
 *     npx tsx --test src/components/ScheduleAccounts.test.tsx
 *
 * Notes:
 *     - A static render shows what is on screen before any click: a
 *       confirmation's text is not in it, only its button.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import {
  SCHEDULE_LEVEL_BUTTONS, levelChange, scheduleAccounts, scheduleNarrowedLine, scheduleRefusedLine,
  type ScheduleAccount,
} from "@motet/client";
import { ScheduleAccounts } from "./ScheduleAccounts";

const REACHES = "`gh` and `git` to github.com";

const account = (status: ScheduleAccount["status"], extra: Partial<ScheduleAccount> = {}): ScheduleAccount => ({
  entry: "github", title: "GitHub", reaches: REACHES, status, approved: status === "allowed", access: "read",
  stale: status === "changed", refused_at: null, ...extra,
});

const draw = (accounts: ScheduleAccount[], busy: string | null = null) =>
  renderToStaticMarkup(
    <ScheduleAccounts
      rows={scheduleAccounts({ schedule_id: "sched-1", accounts }, () => "at 09:00")}
      busy={busy}
      onSet={() => undefined}
    />);

const buttons = (html: string) =>
  [...html.matchAll(/<button[^>]*>(?:<[^>]+>)*([^<]*)/g)].map((m) => m[1]).filter(Boolean);

/** A line's text as drawn: its command names are code. */
const text = (html: string) => html.replace(/<[^>]+>/g, "").replace(/&#x27;/g, "'");

/** What the line's info icon says. */
const said = (html: string) => [...html.matchAll(/aria-label="([^"]*)"/g)].map((m) => m[1]).join(" | ")
  .replace(/&#x27;/g, "'");
const LEVELS = [SCHEDULE_LEVEL_BUTTONS.read, SCHEDULE_LEVEL_BUTTONS.write];

test("a run that was refused an account says when it ran and offers the two levels", () => {
  const html = draw([account("refused", { refused_at: "2026-11-20T09:00:00Z" })]);
  assert.ok(text(html).includes("Refused a run at 09:00: needs your OK"));
  assert.ok(said(html).includes(scheduleRefusedLine("GitHub", "gh and git to github.com", "at 09:00")));
  assert.deepEqual(buttons(html), LEVELS);
  assert.match(html, /data-status="refused"/);
  assert.match(html, /ant-typography-warning/);
});

test("an allowed account shows its level as a pill, then the other level and Remove", () => {
  const read = draw([account("allowed")]);
  assert.match(read, />read only</);
  assert.deepEqual(buttons(read), [levelChange("read").label, "Remove"]);
  const write = draw([account("allowed", { access: "write" })]);
  assert.match(write, />read and write</);
  assert.deepEqual(buttons(write), [levelChange("write").label, "Remove"]);
});

test("an account that needs the person's OK says so and offers Read only and Read and write", () => {
  assert.ok(text(draw([account("waiting")])).includes("Needs your OK"));
  for (const status of ["waiting", "off"] as const) {
    assert.deepEqual(buttons(draw([account(status)])), LEVELS, status);
  }
});

test("an account allowed for something else than the schedule runs now says it changed and asks again", () => {
  const html = draw([account("changed")]);
  assert.ok(text(html).includes("Changed since you allowed it: needs your OK again"));
  assert.deepEqual(buttons(html), LEVELS);
  assert.doesNotMatch(html, /Remove/);
});

test("every button waits while an action runs, and a schedule with no accounts draws nothing", () => {
  assert.match(draw([account("refused")], "s:sched-1"), /disabled=""/);
  assert.equal(draw([]), "");
});

test("a use the organization does not allow says so, with its words behind the info icon, and no button", () => {
  const html = draw([account("not_allowed", { title: "Google Workspace", reason: "organization_not_for_skills" })]);
  assert.deepEqual(buttons(html), []);
  assert.match(html, /data-status="not_allowed"/);
  assert.ok(text(html).includes("Not allowed by your organization"));
  assert.ok(said(html).includes(scheduleNarrowedLine("organization_not_for_skills", "Google Workspace")));
  assert.ok(!text(html).includes("act as you"));
});
